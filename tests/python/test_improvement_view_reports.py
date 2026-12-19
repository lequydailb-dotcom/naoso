"""Reports that compare v4 view trials.

Part one feeds hand-built, untrusted result records through the projection and makes sure each
view field is enforced. Part two reserves a real v4 trial and shows that a report notes the
trial as still pending instead of inventing a result for it.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as store
from improvement_comparison_results import ComparisonResults
from improvement_comparison_results import project_result
import test_improvement_comparison_results as arithmetic_tests
import test_improvement_view_reservations as reservation_tests
import test_improvement_view_sources as source_tests

EXAMPLE_VIEW = {
    'view_id': 'untrusted-example-view',
    'view_hash': '4' * 64,
    'binding_hash': '5' * 64,
}
# These two checks can only be observed, so a v4 result carries them as unknown.
UNOBSERVED_CHECK_IDS = ('actual_reasoning', 'asset_observed_use')
REPLAYED_EVENT_KEY = 'view-report-before-owner-veto'


def remove_effective_view(record):
    del record['effective_view']


def claim_version_two(record):
    record['version'] = 2


def repeat_first_mandatory_check(record):
    first = copy.deepcopy(record['mandatory'][0])
    record['mandatory'].append(first)


class ViewProjectionTests(unittest.TestCase):
    def build_v4_records(self):
        """Take the arithmetic fixture, raise it to v4 and bind it to the example view."""
        plan, agreement, request, record = arithmetic_tests.ResultProjectionTests().fixture()
        request['version'] = 4
        request['view'] = copy.deepcopy(EXAMPLE_VIEW)
        record['version'] = 4
        record['request_hash'] = store._hash(request)
        record['effective_view'] = copy.deepcopy(request['view'])
        for check in record['mandatory']:
            if check['id'] in UNOBSERVED_CHECK_IDS:
                check['verdict'] = 'unknown'
        return [plan, agreement, request, record]

    def project(self, records):
        plan, agreement, request, record = records
        return project_result(plan, agreement, request, 'trial-1', 1, record)

    def test_v4_projection_keeps_unknowns_and_all_eighteen_native_checks(self):
        records = self.build_v4_records()
        mandatory = records[3]['mandatory']
        self.assertEqual(len(mandatory), 18)
        self.assertEqual(self.project(records)['integrity'], 'unknown')
        # Dropping one of the unknown checks still leaves the integrity unknown.
        records[3]['mandatory'] = [item for item in mandatory if item['id'] != 'actual_reasoning']
        self.assertEqual(self.project(records)['integrity'], 'unknown')

    def test_foreign_view_fields_or_a_v2_request_hash_are_rejected(self):
        swapped_values = {
            'view_id': 'foreign-view',
            'view_hash': '0' * 64,
            'binding_hash': '0' * 64,
        }
        for field, value in swapped_values.items():
            records = self.build_v4_records()
            records[3]['effective_view'][field] = value
            with self.subTest(key=field), self.assertRaises(ValueError):
                self.project(records)

        # Hashing the request in its older v2 shape (without the view) must not satisfy v4.
        records = self.build_v4_records()
        v2_request = dict(records[2])
        del v2_request['view']
        v2_request['version'] = 2
        records[3]['request_hash'] = store._hash(v2_request)
        with self.assertRaises(ValueError):
            self.project(records)

    def test_missing_view_old_version_or_repeated_check_is_rejected(self):
        for damage in (remove_effective_view, claim_version_two, repeat_first_mandatory_check):
            records = self.build_v4_records()
            damage(records[3])
            with self.subTest(change=damage), self.assertRaises(ValueError):
                self.project(records)


class ViewSummaryStoreTests(source_tests.SourceFixture, unittest.IsolatedAsyncioTestCase):
    # The reservation helpers call one another through self, so all four are borrowed together.
    _helpers = reservation_tests.ViewReservationTests
    request = _helpers.request
    load = _helpers.load
    bound = _helpers.bound
    live_request = _helpers.live_request

    def new_report(self, results, generation, event_key):
        comparison_id = self.comparison['id']
        return results.create(
            self.owner, comparison_id, expected_generation=generation, event_key=event_key
        )

    def sources_must_stay_closed(self, message):
        return patch.object(self.host, '_snapshot_observe', side_effect=AssertionError(message))

    async def test_pending_v4_trial_is_reported_as_missing_not_invented(self):
        trials, metadata = self.bound()
        live = self.live_request(metadata)
        reservation = trials.reserve(self.owner, live, event_key='view-report-actual-pending-trial')
        trial_id = reservation['trial_id']
        position = live['lineage']['cell_position']
        results = ComparisonResults(self.f.plans)

        with closing(self.assets.store._conn()) as conn:
            meta = results._metadata(conn, self.owner.brain_id, self.comparison['id'])
            cells = results._snapshot(conn, self.owner.brain_id, meta)
            self.assertIsNotNone(cells[position], 'Report snapshot omitted actual v4 ownership')
            self.assertEqual(cells[position]['trial']['id'], trial_id)
            row = conn.execute(
                'SELECT count(*) FROM improvement_trial_results WHERE trial_id=?', (trial_id,)
            ).fetchone()
            self.assertEqual(row[0], 0)

        made = self.new_report(results, self.generation(), 'view-report-missing-real-results')
        report = results.read(self.owner, made['report_id'])
        summary = report['summary']
        self.assertEqual(report['version'], 1)
        self.assertFalse(summary['complete'])
        self.assertEqual(summary['integrity']['missing'], self.comparison['cell_count'])

    async def test_new_report_needs_current_meaning_while_replay_and_history_stay_cold(self):
        self.bound()
        results = ComparisonResults(self.f.plans)
        first_generation = self.generation()
        first_report = self.new_report(results, first_generation, REPLAYED_EVENT_KEY)

        # After that first report, the owner vetoes the proposal.
        proposal_id = self.proposal['id']
        evidence = self.semantic_subject.current_evidence(self.owner, proposal_id)
        self.semantic_subject.arbitrate(
            self.owner,
            proposal_id,
            evidence['receipt_id'],
            verdict='fail',
            reason='Test-only owner veto that must block any new report; not a business decision.',
            expected_binding_hash=evidence['binding_hash'],
            expected_generation=self.generation(),
            event_key='view-report-synthetic-owner-veto',
        )
        vetoed_generation = self.generation()
        with self.assertRaises((PermissionError, store.ConflictError)):
            self.new_report(results, vetoed_generation, 'view-report-deny-after-owner-veto')
        self.assertEqual(self.generation(), vetoed_generation)

        # The old event key is answered from the ledger, so nothing gets decrypted.
        blob_reads = patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Event replay cannot decrypt')
        )
        with blob_reads:
            replay = self.new_report(results, first_generation, REPLAYED_EVENT_KEY)
            self.assertEqual(replay, first_report)
        # Opening a stored report never touches the live sources.
        with self.sources_must_stay_closed('History cannot observe sources'):
            stored = ComparisonResults.from_existing(self.assets)
            history = stored.read(self.owner, first_report['report_id'])
            self.assertFalse(history['summary']['complete'])

    async def test_report_from_before_views_reads_back_byte_exact_on_the_prototype_schema(self):
        results = ComparisonResults(self.f.plans)
        made = self.new_report(
            results, self.generation(), 'view-report-original-legacy-empty-history'
        )
        saved_bytes = self.assets.blobs.read(self.owner.brain_id, made['report_hash'])
        self.freeze(self.views_service())
        # Rebuild the unreleased schema7 shape: view metadata present, but no runtime link table
        # yet (Task3 added it later). No v4 trial or result is made up along the way.
        with self.assets.store._Tx(self.assets.store) as conn:
            conn.execute('DROP TABLE improvement_view_trial_links')
        with self.sources_must_stay_closed('Historical prototype cannot observe sources'):
            stored = ComparisonResults.from_existing(self.assets)
            report = stored.read(self.owner, made['report_id'])
        self.assertEqual(store._json(report).encode(), saved_bytes)
        self.assertEqual(store._hash(report), made['report_hash'])
        self.assertFalse(report['summary']['complete'])


if __name__ == '__main__':
    unittest.main()
