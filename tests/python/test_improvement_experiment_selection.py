"""Technical SQL/Fernet report fixtures exercise selection only, never native readiness.

The complete reports below are host-storage states seeded on purpose. These fixture rows
claim no native or model execution and no business acceptance.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

import improvement_comparison_results as C
import improvement_evaluation as E
import improvement_experiment_protocol as P
import improvement_store as IM
import test_improvement_experiment_lineage as fixtures
from agent_ledger import CallLedger
from improvement_blobs import AssetUnavailable

EXPERIMENT = 'association-experiment'
FIXTURE_REASON = 'technical_storage_fixture'
FIRST_TRIAL = 'it_technical_comparison_0'
SELECTION_REFUSED = (PermissionError, AssetUnavailable, IM.ConflictError)
ATTEMPT_SQL = (
    'INSERT INTO improvement_trial_attempts(trial_id,brain_id,attempt,status,call_id,'
    'engine_at,result_json,created_at,updated_at) '
    "VALUES(?,?,1,'completed',?,?,?,?,?)"
)
ALLOCATION_TABLES = (
    'improvement_trials',
    'agent_calls',
    'improvement_qualification_claims',
    'improvement_case_exposures',
)


class ExperimentSelectionTests(unittest.TestCase):
    def setUp(self):
        lineage = fixtures.LineageTests()
        lineage.setUp()
        self.addCleanup(lineage.doCleanups)
        self.h = lineage
        self.owner = lineage.owner
        self.assets = lineage.assets
        self.store = lineage.store
        self.reports = C.ComparisonResults(lineage.h.plans())
        self.seed_technical_complete_cells()
        self.saved = self.reports.create(
            self.owner,
            lineage.comparison['id'],
            expected_generation=lineage.frozen['generation'],
            event_key='technical-complete-tuning-report',
        )
        summary = self.reports.read(self.owner, self.saved['report_id'])['summary']
        self.assertTrue(summary['selection_supported'])
        self.assertEqual(summary['business_eligibility'], 'unverified')

    # --- seeding technical report cells ------------------------------------------------

    def stored_contract(self):
        with closing(self.store._conn()) as conn:
            row = conn.execute(
                'SELECT contract_json FROM improvement_contracts WHERE manifest_hash=?',
                (self.h.value['contract_hash'],),
            ).fetchone()
        return json.loads(row[0])

    def technical_report(self, contract, trial_id, request, cell, baseline_fails_primary):
        brain = self.owner.brain_id
        output = IM._json({'value': 'technical-' + cell['variant']}).encode()
        output_hash = self.assets.blobs.write(brain, output)
        artifact = E.TrialArtifact(
            contract['output']['path'], hashlib.sha256(output).hexdigest(), output, output.decode()
        )
        primary = contract['primary_metric']['criterion_id']
        rows = []
        for criterion in contract['criteria']:
            failing = (
                baseline_fails_primary
                and cell['variant'] == 'baseline'
                and criterion['id'] == primary
            )
            verdict = 'fail' if failing else 'pass'
            rows.append(E._row(criterion, verdict, FIXTURE_REASON, {'technical': True}))
        evaluation = E._result(contract, {'id': cell['case_id']}, rows, artifact)
        native_checks = [
            {'id': check, 'verdict': 'pass', 'reason': FIXTURE_REASON}
            for check in sorted(C._NATIVE_CHECKS)
        ]
        report = dict(
            version=2,
            trial_id=trial_id,
            attempt=1,
            execution_status='completed',
            request_hash=IM._hash(request),
            experiment_lineage=request['lineage'],
            contract_hash=request['pins']['contract_hash'],
            artifact_hash=output_hash,
            evaluation=evaluation,
            mandatory=native_checks,
            verdict=evaluation['verdict'],
            evidence_origin='synthetic_storage_fixture',
        )
        return report, output, output_hash

    def write_cell_rows(self, ledger, contract, position, cell, request, result_id, built):
        report, output, output_hash = built
        brain = self.owner.brain_id
        trial_id = report['trial_id']
        report_blob = self.assets.blobs.write(brain, IM._json(report).encode())
        pointer = {
            'result_id': result_id,
            'result_hash': IM._hash(report),
            'blob_hash': report_blob,
        }
        request_hash = IM._hash(request)
        now = time.time()
        with self.store._Tx(self.store) as conn:
            trial_row = (
                trial_id,
                brain,
                P.logical_key_v2(request),
                request_hash,
                IM._json(request),
                'completed',
                1,
                1,
                now,
                now,
            )
            conn.execute('INSERT INTO improvement_trials VALUES(?,?,?,?,?,?,?,?,?,?)', trial_row)
            call = ledger.reserve(
                purpose='improve_probe',
                reason_ref=f'improvement_trial:{trial_id}:attempt:1',
                brain_id=brain,
                context_ref='improvement:association-experiment',
                obligation=True,
                mirror_ref='improvement_trial:' + trial_id,
                attempt=1,
                now=now,
                c=conn,
            )
            marked = ledger._mark_engine_in(conn, call, 'technical_fixture', 'unexecuted', now)
            self.assertTrue(marked)
            self.assertTrue(ledger._settle_in(conn, call, 'ok', None, None, None, now))
            conn.execute(ATTEMPT_SQL, (trial_id, brain, call, now, IM._json(pointer), now, now))
            link_row = (
                self.h.comparison['id'],
                brain,
                EXPERIMENT,
                position,
                trial_id,
                request_hash,
                cell['pair_id'],
                cell['case_id'],
                cell['repeat'],
                cell['variant'],
                now,
            )
            conn.execute(
                'INSERT INTO improvement_experiment_trial_links VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                link_row,
            )
            artifact_row = (
                trial_id,
                brain,
                1,
                contract['output']['path'],
                output_hash,
                len(output),
                now,
            )
            conn.execute(
                'INSERT INTO improvement_trial_artifacts VALUES(?,?,?,?,?,?,?)', artifact_row
            )
            result_row = (result_id, trial_id, brain, 1, pointer['result_hash'], report_blob, now)
            conn.execute('INSERT INTO improvement_trial_results VALUES(?,?,?,?,?,?,?)', result_row)

    def seed_technical_complete_cells(self, *, wins=True):
        contract = self.stored_contract()
        ledger = CallLedger(self.store)
        first_arm = self.h.comparison['ordinal'] == 1
        for position in range(self.h.frozen['cell_count']):
            cell = P.matrix_cell(self.h.matrix, position)
            request = deepcopy(self.h.request)
            for field in ('case_id', 'variant', 'repeat'):
                request[field] = cell[field]
            request['lineage'].update(pair_id=cell['pair_id'], cell_position=position)
            suffix = str(position) if first_arm else f'arm2_{position}'
            trial_id = 'it_technical_comparison_' + suffix
            result_id = 'ir_technical_comparison_' + suffix
            built = self.technical_report(contract, trial_id, request, cell, wins)
            self.write_cell_rows(ledger, contract, position, cell, request, result_id, built)

    # --- owner actions and helpers ---------------------------------------------------------

    def select(self, **changes):
        generation = changes.pop('generation', self.saved['generation'])
        key = changes.pop('key', 'select-technical-candidate')
        return self.h.h.plans().select(
            self.owner,
            EXPERIMENT,
            'candidate',
            ordinal=1,
            expected_generation=generation,
            event_key=key,
            **changes,
        )

    def count(self, table):
        return self.h.h.count(table)

    def assert_no_selection(self):
        self.assertEqual(self.count('improvement_experiment_selections'), 0)

    def first_attempt_pointer(self, conn):
        return conn.execute(
            'SELECT result_json FROM improvement_trial_attempts WHERE trial_id=?', (FIRST_TRIAL,)
        ).fetchone()[0]

    def set_first_attempt_pointer(self, conn, pointer):
        conn.execute(
            'UPDATE improvement_trial_attempts SET result_json=? WHERE trial_id=?',
            (pointer, FIRST_TRIAL),
        )

    def incomplete_then_restore(self, *, backward_clock=False):
        with self.store._Tx(self.store) as conn:
            pointer = self.first_attempt_pointer(conn)
            self.set_first_attempt_pointer(conn, None)
        if backward_clock:
            clock = patch('time.time', return_value=1)
        else:
            clock = patch('time.time', wraps=time.time)
        with clock:
            newer = self.reports.create(
                self.owner,
                self.h.comparison['id'],
                expected_generation=self.saved['generation'],
                event_key='technical-later-incomplete-report',
            )
        with self.store._Tx(self.store) as conn:
            self.set_first_attempt_pointer(conn, pointer)
        return newer

    def declare_second(self):
        plans = self.h.h.plans()
        first_candidate = self.h.h.h.candidate
        proposal = json.loads(
            self.assets.blobs.read(self.owner.brain_id, first_candidate['patch_hash'])
        )
        proposal['replacement'] = 'Retain owner rules.\nCheck every subtotal twice.\n'
        challenger = self.h.h.authoring.stage(
            self.owner, EXPERIMENT, proposal, event_key='second-selection-proposal'
        )
        bound = plans.bind_arm(
            self.owner,
            EXPERIMENT,
            challenger['candidate_id'],
            challenger['edit_authority']['authority_id'],
            expected_generation=self.saved['generation'],
            event_key='second-selection-arm',
        )
        frozen = plans.freeze(
            self.owner,
            EXPERIMENT,
            2,
            'tuning',
            expected_generation=bound['generation'],
            event_key='second-selection-tuning',
        )
        return bound, frozen

    # --- cases -------------------------------------------------------------------

    def test_selecting_the_candidate_pins_the_exact_complete_tuning_report_only(self):
        before = {table: self.count(table) for table in ALLOCATION_TABLES}
        selected = self.select()
        with closing(self.store._conn()) as conn:
            row = conn.execute('SELECT * FROM improvement_experiment_selections').fetchone()
        self.assertEqual(row['choice'], 'candidate')
        self.assertEqual(row['ordinal'], 1)
        pinned = [[self.saved['report_id'], self.saved['report_hash']]]
        self.assertEqual(json.loads(row['evidence_json']), pinned)
        self.assertEqual(selected['generation'], self.saved['generation'] + 1)
        # Selection allocates no final work of any kind.
        self.assertEqual({table: self.count(table) for table in before}, before)

    def test_replaying_a_selection_after_stop_and_revoke_stays_cold(self):
        selected = self.select()
        self.h.h.host.revoke(
            self.owner, EXPERIMENT, expected_generation=1, event_key='revoke-selected-context'
        )
        self.h.h.h.records().begin_stop(
            self.owner,
            EXPERIMENT,
            kind='cancelled',
            reason='owner_requested',
            expected_generation=selected['generation'],
            event_key='stop-selected-experiment',
        )
        cold_read = AssertionError('Historical selection replay cannot decrypt')
        cold_observe = AssertionError('Historical selection replay cannot observe')
        with (
            patch.object(self.assets.blobs, 'read', side_effect=cold_read),
            patch.object(self.h.h.host, '_snapshot_observe', side_effect=cold_observe),
        ):
            self.assertEqual(self.select(), selected)

    def test_a_newer_incomplete_report_cannot_be_skipped_for_an_older_good_one(self):
        with self.store._Tx(self.store) as conn:
            self.set_first_attempt_pointer(conn, None)
        newer = self.reports.create(
            self.owner,
            self.h.comparison['id'],
            expected_generation=self.saved['generation'],
            event_key='technical-newer-incomplete-report',
        )
        with self.assertRaises(SELECTION_REFUSED):
            self.select(generation=newer['generation'])
        self.assert_no_selection()

    def test_report_order_holds_even_when_the_wall_clock_runs_backward(self):
        newer = self.incomplete_then_restore(backward_clock=True)
        with self.assertRaises(SELECTION_REFUSED):
            self.select(generation=newer['generation'])
        self.assert_no_selection()

    def test_publishing_again_explicitly_can_pin_an_existing_immutable_report(self):
        newer = self.incomplete_then_restore()
        republished = self.reports.create(
            self.owner,
            self.h.comparison['id'],
            expected_generation=newer['generation'],
            event_key='technical-republish-complete-report',
        )
        self.assertEqual(republished['report_id'], self.saved['report_id'])
        selected = self.select(generation=republished['generation'])
        self.assertEqual(selected['generation'], republished['generation'] + 1)

    def test_another_declared_tuning_arm_cannot_be_dropped_after_a_good_result(self):
        _, frozen = self.declare_second()
        with self.assertRaisesRegex(PermissionError, 'report_unavailable'):
            self.select(generation=frozen['generation'])
        self.assert_no_selection()

    def test_every_declared_report_is_pinned_even_when_the_other_arm_only_ties(self):
        bound, frozen = self.declare_second()
        with closing(self.store._conn()) as conn:
            comparison = dict(
                conn.execute(
                    'SELECT * FROM improvement_comparisons WHERE id=?', (frozen['comparison_id'],)
                ).fetchone()
            )
        matrix = json.loads(
            self.assets.blobs.read(self.owner.brain_id, comparison['matrix_blob_hash'])
        )
        second_arm = deepcopy(self.h.request)
        second_arm['pins']['candidate_bundle_hash'] = bound['envelope_hash']
        second_arm['lineage'].update(
            comparison_id=comparison['id'],
            comparison_hash=P.comparison_hash(comparison),
            matrix_hash=comparison['matrix_hash'],
            arm_ordinal=2,
            arm_hash=bound['envelope_hash'],
            candidate_id=bound['candidate_id'],
        )
        with (
            patch.object(self.h, 'comparison', comparison),
            patch.object(self.h, 'matrix', matrix),
            patch.object(self.h, 'request', second_arm),
        ):
            self.seed_technical_complete_cells(wins=False)
        tie = self.reports.create(
            self.owner,
            comparison['id'],
            expected_generation=frozen['generation'],
            event_key='complete-other-tuning-arm',
        )
        summary = self.reports.read(self.owner, tie['report_id'])['summary']
        self.assertTrue(summary['complete'])
        self.assertFalse(summary['selection_supported'])
        selected = self.select(generation=tie['generation'])
        self.assertEqual(selected['generation'], tie['generation'] + 1)
        with closing(self.store._conn()) as conn:
            stored = conn.execute(
                'SELECT evidence_json FROM improvement_experiment_selections'
            ).fetchone()
        expected = [
            [self.saved['report_id'], self.saved['report_hash']],
            [tie['report_id'], tie['report_hash']],
        ]
        self.assertEqual(json.loads(stored[0]), expected)

    def test_a_changed_report_policy_cannot_authorise_the_candidate(self):
        real_policy = C.ComparisonResults._policy

        def drifted_policy(value):
            return {**real_policy(value), 'source_hash': '0' * 64}

        with patch.object(C.ComparisonResults, '_policy', side_effect=drifted_policy):
            with self.assertRaisesRegex(PermissionError, 'report_unavailable'):
                self.select()
        self.assert_no_selection()

    def test_source_drift_at_the_last_policy_read_rolls_back_the_selection(self):
        real_policy = C.ComparisonResults._policy
        reads = []

        def drift_on_second_read(value):
            policy = real_policy(value)
            reads.append(True)
            if len(reads) == 2:
                self.h.h.f.protected.write_bytes(
                    b'Protected source changed at final selection policy read.\n'
                )
            return policy

        with (
            patch.object(C.ComparisonResults, '_policy', side_effect=drift_on_second_read),
            self.assertRaises(IM.ConflictError),
        ):
            self.select()
        self.assertEqual(len(reads), 2)
        self.assert_no_selection()

    def test_revoking_the_chosen_authority_during_a_slow_report_read_cannot_seal(self):
        real_read = C.ComparisonResults.read
        revoked = []

        def read_then_revoke(reader, *args, **kwargs):
            outcome = real_read(reader, *args, **kwargs)
            if not revoked:
                revoked.append(True)
                self.h.h.authoring.records.revoke_authority(
                    self.owner,
                    self.h.bound['authority_id'],
                    expected_generation=1,
                    event_key='revoke-during-selection-read',
                )
            return outcome

        with (
            patch.object(C.ComparisonResults, 'read', read_then_revoke),
            self.assertRaises((PermissionError, IM.ConflictError)),
        ):
            self.select()
        self.assert_no_selection()

    def test_selection_seals_edits_yet_final_execution_stays_closed(self):
        selected = self.select()
        first_candidate = self.h.h.h.candidate
        proposal = json.loads(
            self.assets.blobs.read(self.owner.brain_id, first_candidate['patch_hash'])
        )
        with self.assertRaisesRegex(IM.ConflictError, 'sealed'):
            self.h.h.authoring.stage(
                self.owner, EXPERIMENT, proposal, event_key='no-selected-arm-edits'
            )
        frozen = self.h.h.plans().freeze(
            self.owner,
            EXPERIMENT,
            1,
            'final',
            expected_generation=selected['generation'],
            event_key='freeze-after-actual-report-selection',
        )
        self.assertEqual(frozen['kind'], 'final')
        from improvement_experiment_admission import ExperimentAdmission

        watched = ('improvement_trials', 'agent_calls', 'improvement_qualification_claims')
        before = tuple(self.count(table) for table in watched)
        with self.assertRaises((PermissionError, IM.ConflictError)):
            ExperimentAdmission(self.h.h.plans()).admit(
                self.owner,
                EXPERIMENT,
                frozen['comparison_id'],
                0,
                expected_generation=frozen['generation'],
                event_key='final-remains-unavailable-after-selection',
            )
        self.assertEqual(tuple(self.count(table) for table in watched), before)


if __name__ == '__main__':
    unittest.main()
