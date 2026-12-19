"""Legacy pins or renamed holdout metadata can never wipe out B's final readiness rules."""

from _paths import ROOT, SERVER  # noqa: F401

import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from unittest.mock import patch

import improvement_cases as IC
import improvement_experiment_protocol as P
import improvement_store as IM
import test_improvement_experiment_lineage as fixtures
from improvement_experiment_admission import ExperimentAdmission
from improvement_trial_admission import TrialAdmission
from improvement_trials import TrialStore

EXPERIMENT = 'association-experiment'
QUALIFICATION_REFUSAL = 'experiment_qualification'
VERSION_REFUSAL = 'experiment_request_version_required'
FINAL_UNAVAILABLE = 'experiment_(?:final|candidate)_execution_unavailable'
COUNTED_TABLES = (
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_case_exposures',
    'improvement_trials',
    'agent_calls',
    'improvement_events',
)
RESERVATION_SQL = 'SELECT id FROM improvement_qualification WHERE case_set_id=? AND brain_id=?'
SWAPPED_SPLIT = {'qualification': 'tuning', 'tuning': 'qualification'}


class ExperimentQualificationTests(unittest.TestCase):
    def setUp(self):
        lineage = fixtures.LineageTests()
        lineage.setUp()
        self.addCleanup(lineage.doCleanups)
        self.h = lineage
        self.owner = lineage.owner
        self.assets = lineage.assets
        self.store = lineage.store
        self.cases = IC.CaseStore(self.assets)
        self.legacy = lineage.h.h.admitted.request

    # --- helpers -----------------------------------------------------------------

    def counts(self):
        count_rows = self.h.h.count
        return {table: count_rows(table) for table in COUNTED_TABLES}

    @contextmanager
    def counts_unchanged(self):
        before = self.counts()
        yield
        self.assertEqual(self.counts(), before)

    def no_decrypt(self, message):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    def refused(self, pattern=QUALIFICATION_REFUSAL):
        return self.assertRaisesRegex(PermissionError, pattern)

    def reserve(self, *, case_set_id=None, pins=None, key='no-early-qualification', **kwargs):
        chosen_set = case_set_id or self.legacy['case_set_id']
        chosen_pins = self.legacy['pins'] if pins is None else pins
        return self.cases.reserve_qualification(
            self.owner, chosen_set, chosen_pins, event_key=key, **kwargs
        )

    def renamed_pins(self, experiment_id, case_set_hash=None):
        pins = dict(self.legacy['pins'], experiment_id=experiment_id)
        if case_set_hash is not None:
            pins['case_set_hash'] = case_set_hash
        return pins

    def keep_base(self, event_key, plans=None, owner=None, generation=None):
        plans = plans or self.h.h.plans()
        plans.select(
            owner or self.owner,
            EXPERIMENT,
            'keep_base',
            ordinal=None,
            expected_generation=self.h.frozen['generation'] if generation is None else generation,
            event_key=event_key,
        )

    def legacy_reservation_id(self, connection):
        lookup = (self.legacy['case_set_id'], self.owner.brain_id)
        return connection.execute(RESERVATION_SQL, lookup).fetchone()[0]

    def source_cases(self):
        return self.h.h.h.h.f.cases

    def clone(self, *, relabel=False, rename_family=True):
        copies = []
        for original in self.source_cases():
            family = original['family_key']
            split = original['split']
            copies.append(
                {
                    **original,
                    'id': 'alias-' + original['id'],
                    'family_key': 'alias-' + family if rename_family else family,
                    'split': SWAPPED_SPLIT.get(split, split) if relabel else split,
                    'evaluator_refs': [],
                }
            )
        stored = self.cases.put_case_set(self.owner, copies, 896, event_key='alias-case-set')
        return stored, copies

    # --- cases -------------------------------------------------------------------

    def test_nine_legacy_pins_alone_cannot_open_experiment_qualification(self):
        with self.counts_unchanged():
            with self.no_decrypt('Unready qualification cannot decrypt'), self.refused():
                self.reserve()

    def test_a_new_experiment_id_does_not_hide_the_frozen_b_case_set(self):
        pins = self.renamed_pins('renamed-legacy-experiment')
        with self.counts_unchanged(), self.refused():
            self.reserve(pins=pins)

    def test_renaming_set_and_families_still_ties_to_the_original_source(self):
        renamed = [
            dict(
                original,
                id='renamed-' + original['id'],
                family_key='renamed-' + original['family_key'],
                evaluator_refs=[],
            )
            for original in self.source_cases()
        ]
        stored = self.cases.put_case_set(
            self.owner, renamed, 797, event_key='renamed-family-case-set'
        )
        pins = self.renamed_pins('renamed-everything', stored['manifest_hash'])
        guard_first = AssertionError('Readiness guard must precede legacy claim handling')
        with self.counts_unchanged():
            with patch.object(self.cases, '_row', side_effect=guard_first), self.refused():
                self.reserve(case_set_id=stored['case_set_id'], pins=pins)

    def test_consuming_directly_cannot_skip_readiness_or_the_stop(self):
        with closing(self.store._conn()) as conn:
            reservation = self.legacy_reservation_id(conn)
        self.keep_base('stop-before-direct-consume')
        with self.counts_unchanged(), self.refused():
            self.cases.consume_qualification(
                self.owner, reservation, self.legacy['pins'], event_key='no-direct-consume'
            )
        with closing(self.store._conn()) as conn:
            status = conn.execute(
                'SELECT status FROM improvement_qualification WHERE id=?', (reservation,)
            ).fetchone()[0]
            self.assertEqual(status, 'reserved')

    def test_an_old_reserve_event_replays_after_the_stop_with_no_new_authority(self):
        with closing(self.store._conn()) as conn:
            earlier = conn.execute(
                'SELECT event_key,result_json FROM improvement_events '
                "WHERE operation='qualification_reserve'"
            ).fetchone()
        self.keep_base('stop-before-historical-claim-read')
        with self.counts_unchanged(), self.no_decrypt('Replay cannot decrypt'):
            replay = self.reserve(key=earlier['event_key'])
            self.assertEqual(replay, json.loads(earlier['result_json']))

    def test_relabelling_qualification_as_tuning_keeps_the_ownership(self):
        stored, _ = self.clone(relabel=True)
        pins = self.renamed_pins('renamed-reclassified', stored['manifest_hash'])
        with self.counts_unchanged():
            with self.no_decrypt('No unavailable private input'), self.refused():
                self.reserve(case_set_id=stored['case_set_id'], pins=pins)

    def test_a_legacy_trial_with_every_identity_renamed_is_still_refused(self):
        stored, copies = self.clone(relabel=True)
        request = deepcopy(self.legacy)
        request.pop('qualification_id', None)
        tuning_id = next(case['id'] for case in copies if case['split'] == 'tuning')
        request.update(case_set_id=stored['case_set_id'], case_id=tuning_id)
        request['pins'].update(
            experiment_id='renamed-reclassified', case_set_hash=stored['manifest_hash']
        )
        with self.counts_unchanged(), self.no_decrypt('No unavailable private input'):
            with self.refused(VERSION_REFUSAL):
                TrialStore(self.assets).reserve(
                    self.owner, request, event_key='no-renamed-legacy-trial'
                )
            with self.refused(VERSION_REFUSAL):
                self.h.h.host.context_loader(self.owner, request)

    def test_parallel_alias_reservations_leave_no_claim_or_event(self):
        stored, _ = self.clone()
        pins = self.renamed_pins('concurrent-renamed', stored['manifest_hash'])

        def attempt(index):
            try:
                self.reserve(
                    case_set_id=stored['case_set_id'],
                    pins=pins,
                    key=f'concurrent-unavailable-{index}',
                )
            except PermissionError as refusal:
                return str(refusal)
            return 'unexpected_success'

        with self.counts_unchanged():
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(attempt, range(2)))
            self.assertEqual(results, ['experiment_qualification_lineage_required'] * 2)

    def test_ownership_belongs_to_one_brain_and_spares_unrelated_work(self):
        from improvement_experiment_qualification import experiment_owned

        case_set = self.legacy['case_set_id']
        pins = self.legacy['pins']
        unrelated_pins = dict(pins, experiment_id='unrelated-experiment', case_set_hash='0' * 64)
        other_brain = self.h.h.f.other.brain_id
        with closing(self.store._conn()) as conn:
            self.assertTrue(experiment_owned(conn, self.owner.brain_id, case_set, pins))
            self.assertFalse(experiment_owned(conn, other_brain, case_set, pins))
            self.assertFalse(
                experiment_owned(conn, self.owner.brain_id, 'unrelated-case-set', unrelated_pins)
            )

    def test_a_row_already_consumed_cannot_back_a_new_b_consumption(self):
        with self.store._Tx(self.store) as conn:
            reservation = self.legacy_reservation_id(conn)
            # Sets up historical state for the test; it grants no new consumption authority.
            conn.execute(
                "UPDATE improvement_qualification SET status='consumed',consumed_at=1 WHERE id=?",
                (reservation,),
            )
        with self.counts_unchanged(), self.refused():
            self.cases.consume_qualification(
                self.owner, reservation, self.legacy['pins'], event_key='no-reuse-consumed-b-row'
            )

    def test_owner_admission_under_a_new_name_stops_before_any_preparation(self):
        admission = TrialAdmission(self.h.h.host)
        public = dict(
            self.h.h.h.h.public,
            experiment_id='renamed-owner-admission',
            event_key='no-renamed-owner-start',
        )
        prepare_guard = AssertionError('Ownership check must precede all preparation')
        with self.counts_unchanged():
            with patch.object(admission, '_prepare', side_effect=prepare_guard):
                with self.refused(VERSION_REFUSAL):
                    admission.admit(self.owner, public)

    def final_requests(self):
        # A hand-made DB state for the still-gated moment after selection. It does not
        # stand for a real tuning report or an accepted proposal.
        fixture_key = 'technical-final-selection-fixture'
        selection_row = (
            EXPERIMENT,
            self.owner.brain_id,
            'candidate',
            1,
            self.h.created['definition_hash'],
            '[]',
            fixture_key,
            time.time(),
        )
        with self.store._Tx(self.store) as conn:
            conn.execute(
                'INSERT INTO improvement_experiment_selections VALUES(?,?,?,?,?,?,?,?)',
                selection_row,
            )
            self.assets._event(
                conn, self.owner, fixture_key, 'technical_final_fixture', {}, {'technical': True}
            )
        frozen = self.h.h.plans().freeze(
            self.owner,
            EXPERIMENT,
            1,
            'final',
            expected_generation=self.h.frozen['generation'],
            event_key='technical-final-matrix',
        )
        with closing(self.store._conn()) as conn:
            comparison_row = conn.execute(
                'SELECT * FROM improvement_comparisons WHERE id=?', (frozen['comparison_id'],)
            ).fetchone()
            comparison = dict(comparison_row)
            split_rows = conn.execute(
                'SELECT id,split FROM improvement_cases WHERE case_set_id=?',
                (self.legacy['case_set_id'],),
            )
            split_of = {row['id']: row['split'] for row in split_rows}
        matrix_bytes = self.assets.blobs.read(self.owner.brain_id, comparison['matrix_blob_hash'])
        matrix = json.loads(matrix_bytes)
        lineage_update = dict(
            comparison_id=comparison['id'],
            comparison_hash=P.comparison_hash(comparison),
            matrix_hash=comparison['matrix_hash'],
        )
        planned = []
        for position in range(frozen['cell_count']):
            cell = P.matrix_cell(matrix, position)
            request = deepcopy(self.h.request)
            for field in ('case_id', 'repeat', 'variant'):
                request[field] = cell[field]
            request['lineage'].update(
                lineage_update, pair_id=cell['pair_id'], cell_position=position
            )
            planned.append((split_of[cell['case_id']], request))
        return frozen, planned

    def assert_final_cell_blocked(self, frozen, request):
        position = request['lineage']['cell_position']
        with self.refused(FINAL_UNAVAILABLE):
            TrialStore(self.assets).reserve(self.owner, request, event_key=f'no-final-{position}')
        with self.refused(FINAL_UNAVAILABLE):
            with closing(self.store._conn()) as conn:
                self.h.h.host._bound(conn, self.owner, request, allow_unlinked=True)
        with self.assertRaises(PermissionError):
            self.h.h.host.context_loader(self.owner, request)
        with self.assertRaises((PermissionError, IM.ConflictError)):
            ExperimentAdmission(self.h.h.plans()).admit(
                self.owner,
                EXPERIMENT,
                request['lineage']['comparison_id'],
                position,
                expected_generation=frozen['generation'],
                event_key=f'no-final-admission-{position}',
            )

    def test_frozen_final_blocks_every_variant_and_regression_with_no_allocation(self):
        frozen, planned = self.final_requests()
        answer_hashes = {IM._hash(case['answer']) for case in self.source_cases()}
        before = self.counts()
        covered = set()
        with patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as reads:
            for split, request in planned:
                covered.add((split, request['variant']))
                # First show the frozen final lineage itself is valid, so the refusal below
                # can only come from the missing C/D execution dependency.
                self.assertEqual(self.h.load(request)['comparison']['kind'], 'final')
                with self.subTest(split=split, variant=request['variant']):
                    self.assert_final_cell_blocked(frozen, request)
        expected_cells = {
            (split, variant)
            for split in ('qualification', 'regression')
            for variant in ('baseline', 'candidate')
        }
        self.assertEqual(covered, expected_cells)
        decrypted = {call.args[1] for call in reads.call_args_list}
        self.assertFalse(answer_hashes & decrypted)
        self.assertEqual(self.counts(), before)

    def test_consumption_from_before_b_replays_after_stop_but_a_new_event_fails(self):
        from test_improvement_comparison_plans import ComparisonPlanTests

        earlier_case = ComparisonPlanTests()
        earlier_case.setUp()
        self.addCleanup(earlier_case.doCleanups)
        old_cases = IC.CaseStore(earlier_case.assets)
        request = earlier_case.h.admitted.request

        def consume(event_key):
            return old_cases.consume_qualification(
                earlier_case.owner,
                request['qualification_id'],
                request['pins'],
                event_key=event_key,
            )

        consumed = consume('actual-pre-b-consumption')
        created = earlier_case.create()
        self.keep_base(
            'keep-base-after-historical-consumption',
            plans=earlier_case.plans(),
            owner=earlier_case.owner,
            generation=created['generation'],
        )
        decrypt_guard = AssertionError('Historical replay cannot decrypt')
        with patch.object(earlier_case.assets.blobs, 'read', side_effect=decrypt_guard):
            self.assertEqual(consume('actual-pre-b-consumption'), consumed)
            with self.refused():
                consume('new-event-is-not-replay')

    def test_keep_base_holds_existing_claims_and_allocates_no_final_work(self):
        before = self.counts()
        self.keep_base('keep-base-no-final-qualification')
        after = self.counts()

        def without_events(tally):
            return {table: count for table, count in tally.items() if table != 'improvement_events'}

        self.assertEqual(without_events(after), without_events(before))
        self.assertEqual(after['improvement_events'], before['improvement_events'] + 1)


if __name__ == '__main__':
    unittest.main()
