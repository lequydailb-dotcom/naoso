"""Comparison reports over v4 view trials.

The first half projects untrusted, hand-made result records and checks every view field is
enforced. The second half uses a genuinely reserved v4 trial to show a report records that the
trial is pending without ever making up a result for it.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_comparison_results import ComparisonResults, project_result
import test_improvement_comparison_results as arithmetic
import test_improvement_view_sources as sources
import test_improvement_view_reservations as reservations

UNTRUSTED_VIEW = {
    'view_id': 'untrusted-example-view',
    'view_hash': '4' * 64,
    'binding_hash': '5' * 64,
}
OBSERVATION_ONLY_CHECKS = ('actual_reasoning', 'asset_observed_use')
REPORT_REPLAY_EVENT = 'view-report-before-owner-veto'


def _drop_view(result):
    result.pop('effective_view')


def _downgrade_version(result):
    result.update(version=2)


def _duplicate_first_check(result):
    result['mandatory'].append(copy.deepcopy(result['mandatory'][0]))


class ViewProjectionTests(unittest.TestCase):
    def _v4_inputs(self):
        """Arithmetic fixture records lifted to v4 and bound to an untrusted example view."""
        plan, agreement, request, result = arithmetic.ResultProjectionTests().fixture()
        request.update(version=4, view=copy.deepcopy(UNTRUSTED_VIEW))
        result.update(
            version=4,
            request_hash=IM._hash(request),
            effective_view=copy.deepcopy(request['view']),
        )
        for check in result['mandatory']:
            if check['id'] in OBSERVATION_ONLY_CHECKS:
                check['verdict'] = 'unknown'
        return plan, agreement, request, result

    def _project(self, inputs):
        plan, agreement, request, result = inputs
        return project_result(plan, agreement, request, 'trial-1', 1, result)

    def test_explicit_v4_projection_preserves_both_unknowns_and_all_eighteen_native_checks(self):
        inputs = self._v4_inputs()
        result = inputs[3]
        self.assertEqual(len(result['mandatory']), 18)
        self.assertEqual(self._project(inputs)['integrity'], 'unknown')
        result['mandatory'] = [
            check for check in result['mandatory'] if check['id'] != 'actual_reasoning'
        ]
        self.assertEqual(self._project(inputs)['integrity'], 'unknown')

    def test_view_identity_and_legacy_hash_substitution_are_never_accepted(self):
        for field in ('view_id', 'view_hash', 'binding_hash'):
            inputs = self._v4_inputs()
            replacement = 'foreign-view' if field == 'view_id' else '0' * 64
            inputs[3]['effective_view'][field] = replacement
            with self.subTest(key=field), self.assertRaises(ValueError):
                self._project(inputs)

        # A result hashed against the v2 form of the request (no view) must not pass for v4.
        inputs = self._v4_inputs()
        request, result = inputs[2], inputs[3]
        legacy_request = {key: value for key, value in request.items() if key != 'view'}
        result['request_hash'] = IM._hash(legacy_request | {'version': 2})
        with self.assertRaises(ValueError):
            self._project(inputs)

    def test_missing_view_wrong_result_version_and_duplicate_native_id_reject(self):
        for corrupt in (_drop_view, _downgrade_version, _duplicate_first_check):
            inputs = self._v4_inputs()
            corrupt(inputs[3])
            with self.subTest(change=corrupt), self.assertRaises(ValueError):
                self._project(inputs)


class ViewSummaryStoreTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    # Borrowed from the reservations tests, which call each other by these names.
    request = reservations.ViewReservationTests.request
    load = reservations.ViewReservationTests.load
    bound = reservations.ViewReservationTests.bound
    live_request = reservations.ViewReservationTests.live_request

    def _create_report(self, results, generation, event_key):
        return results.create(
            self.owner, self.comparison['id'], expected_generation=generation, event_key=event_key
        )

    def _forbid_source_observation(self, message):
        return patch.object(self.host, '_snapshot_observe', side_effect=AssertionError(message))

    async def test_actual_pending_view_trial_is_captured_without_fabricating_a_result(self):
        trials, metadata = self.bound()
        request = self.live_request(metadata)
        reserved = trials.reserve(self.owner, request, event_key='view-report-actual-pending-trial')
        trial_id = reserved['trial_id']
        cell = request['lineage']['cell_position']
        results = ComparisonResults(self.f.plans)
        with closing(self.assets.store._conn()) as conn:
            comparison = results._metadata(conn, self.owner.brain_id, self.comparison['id'])
            snapshot = results._snapshot(conn, self.owner.brain_id, comparison)
            self.assertIsNotNone(snapshot[cell], 'Report snapshot omitted actual v4 ownership')
            self.assertEqual(snapshot[cell]['trial']['id'], trial_id)
            stored_results = conn.execute(
                'SELECT count(*) FROM improvement_trial_results WHERE trial_id=?', (trial_id,)
            ).fetchone()[0]
            self.assertEqual(stored_results, 0)

        created = self._create_report(
            results, self.generation(), 'view-report-missing-real-results'
        )
        report = results.read(self.owner, created['report_id'])
        self.assertEqual(report['version'], 1)
        self.assertFalse(report['summary']['complete'])
        self.assertEqual(report['summary']['integrity']['missing'], self.comparison['cell_count'])

    async def test_current_report_requires_current_meaning_but_history_and_replay_stay_cold(self):
        self.bound()
        results = ComparisonResults(self.f.plans)
        original_generation = self.generation()
        created = self._create_report(results, original_generation, REPORT_REPLAY_EVENT)

        # The owner vetoes the proposal after the first report exists.
        evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.semantic_subject.arbitrate(
            self.owner,
            self.proposal['id'],
            evidence['receipt_id'],
            verdict='fail',
            reason='Synthetic owner veto must fence new report creation; no real business decision.',
            expected_binding_hash=evidence['binding_hash'],
            expected_generation=self.generation(),
            event_key='view-report-synthetic-owner-veto',
        )
        generation_after_veto = self.generation()
        with self.assertRaises((PermissionError, IM.ConflictError)):
            self._create_report(results, generation_after_veto, 'view-report-deny-after-owner-veto')
        self.assertEqual(self.generation(), generation_after_veto)

        # Replaying the old event answers from the ledger, without decrypting anything.
        no_decrypt = AssertionError('Event replay cannot decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=no_decrypt):
            replayed = self._create_report(results, original_generation, REPORT_REPLAY_EVENT)
            self.assertEqual(replayed, created)
        # Reading history never looks at the live sources.
        with self._forbid_source_observation('History cannot observe sources'):
            history = ComparisonResults.from_existing(self.assets).read(
                self.owner, created['report_id']
            )
            self.assertFalse(history['summary']['complete'])

    async def test_pre_view_missing_result_report_keeps_exact_history_on_metadata_only_prototype(
        self,
    ):
        results = ComparisonResults(self.f.plans)
        created = self._create_report(
            results, self.generation(), 'view-report-original-legacy-empty-history'
        )
        original_bytes = self.assets.blobs.read(self.owner.brain_id, created['report_hash'])
        self.freeze(self.views_service())
        # Recreate the earlier, never shipped schema7 layout: it had view metadata but not yet the
        # runtime link table that Task3 introduced. No v4 trial or result is invented.
        with self.assets.store._Tx(self.assets.store) as conn:
            conn.execute('DROP TABLE improvement_view_trial_links')
        with self._forbid_source_observation('Historical prototype cannot observe sources'):
            report = ComparisonResults.from_existing(self.assets).read(
                self.owner, created['report_id']
            )
        self.assertEqual(IM._json(report).encode(), original_bytes)
        self.assertEqual(IM._hash(report), created['report_hash'])
        self.assertFalse(report['summary']['complete'])


if __name__ == '__main__':
    unittest.main()
