"""M2F simulated feasibility: the full owner workflow on real services, one scenario per outcome.

Each cell result in this file is a labelled synthetic storage fixture (`evidence_origin:
synthetic_storage_fixture`). The tests show the mechanism works: the comparison report, the
path that keeps the baseline, the evidence gate on apply, the scoped overlay and the revert
that only moves a pointer.
None of it is model-backed feasibility, native readiness or business evidence.

The scenarios:
  win      the candidate fixes the primary criterion -> tuning eligible -> manual trial apply -> revert
  tie      both variants pass everything -> inconclusive -> the owner keeps the baseline
  loss     the candidate breaks a required criterion -> rejected -> apply and selection refused
  unknown  candidate cells hold unknown verdicts -> inconclusive, coverage kept, baseline kept
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import improvement_activation as IA
import improvement_comparison_results as C
import improvement_evaluation as E
import improvement_experiment_protocol as P
import improvement_store as IM
import test_improvement_experiment_lineage as fixtures
import turn_context
from agent_ledger import CallLedger

AGENT = {'key': 'agent-ke-toan-1', 'slug': 'ke-toan'}
EXPERIMENT = 'association-experiment'
FIXTURE_REASON = 'simulated_storage_fixture'
CELL_FIELDS = ('case_id', 'variant', 'repeat')
ATTEMPT_SQL = (
    'INSERT INTO improvement_trial_attempts(trial_id,brain_id,attempt,status,call_id,engine_at,'
    "result_json,created_at,updated_at) VALUES(?,?,1,'completed',?,?,?,?,?)"
)


def all_pass(variant, criterion):
    return 'pass'


class SimulatedFeasibilityTests(unittest.TestCase):
    def setUp(self):
        lineage = fixtures.LineageTests()
        lineage.setUp()
        self.addCleanup(lineage.doCleanups)
        self.h = lineage
        self.owner = lineage.owner
        self.assets = lineage.assets
        self.store = lineage.store
        plan_case = lineage.h
        self.plans = plan_case.plans()
        self.reports = C.ComparisonResults(self.plans)
        self.candidate = plan_case.h.candidate
        self.skill = Path(plan_case.f.skill)
        self.root = Path(self.owner.brain_id)
        self.canonical = self.skill.read_bytes()
        # Apply needs the owner to approve this exact diff while the experiment is still open.
        plan_case.authoring.authorize_diff(
            self.owner,
            self.candidate['candidate_id'],
            expected_generation=1,
            before_hash=self.candidate['base_hash'],
            after_hash=self.candidate['content_hash'],
            event_key='feasibility-exact-diff',
        )

        def agent_key(brain, slug):
            return AGENT['key'] if slug == AGENT['slug'] else ''

        self.activations = IA.Activations(self.assets, agent_key=agent_key)
        IA.configure(self.store.path, self.assets.blobs)
        self.addCleanup(IA.configure, None, None)
        with closing(self.store._conn()) as conn:
            stored = conn.execute(
                'SELECT contract_json FROM improvement_contracts WHERE manifest_hash=?',
                (lineage.value['contract_hash'],),
            ).fetchone()
        self.contract = json.loads(stored[0])
        self.primary = self.contract['primary_metric']['criterion_id']
        self.required = next(
            criterion['id']
            for criterion in self.contract['criteria']
            if criterion['category'] == 'mandatory' or criterion['critical']
        )

    # --- verdict rules for the scenarios ----------------------------------------------

    def baseline_misses_primary(self, variant, criterion):
        return 'fail' if variant == 'baseline' and criterion == self.primary else 'pass'

    def candidate_breaks_required(self, variant, criterion):
        return 'fail' if variant == 'candidate' and criterion == self.required else 'pass'

    # --- synthetic cells ---------------------------------------------------------------

    def cell_request(self, cell, position):
        request = deepcopy(self.h.request)
        for field in CELL_FIELDS:
            request[field] = cell[field]
        request['lineage'].update(pair_id=cell['pair_id'], cell_position=position)
        return request

    def fixture_report(self, trial_id, request, cell, verdict):
        brain = self.owner.brain_id
        output = IM._json({'value': 'simulated-' + cell['variant']}).encode()
        output_hash = self.assets.blobs.write(brain, output)
        artifact = E.TrialArtifact(
            self.contract['output']['path'],
            hashlib.sha256(output).hexdigest(),
            output,
            output.decode(),
        )
        criteria_rows = []
        for criterion in self.contract['criteria']:
            chosen = verdict(cell['variant'], criterion['id'])
            criteria_rows.append(E._row(criterion, chosen, FIXTURE_REASON, {'simulated': True}))
        evaluation = E._result(self.contract, {'id': cell['case_id']}, criteria_rows, artifact)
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

    def store_cell(self, ledger, position, cell, request, report, output, output_hash):
        brain = self.owner.brain_id
        trial_id = report['trial_id']
        result_id = f'ir_feasibility_{position}'
        report_blob = self.assets.blobs.write(brain, IM._json(report).encode())
        pointer = {
            'result_id': result_id,
            'result_hash': IM._hash(report),
            'blob_hash': report_blob,
        }
        request_hash = IM._hash(request)
        now = time.time()
        with self.store._Tx(self.store) as conn:
            conn.execute(
                'INSERT INTO improvement_trials VALUES(?,?,?,?,?,?,?,?,?,?)',
                (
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
                ),
            )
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
            marked = ledger._mark_engine_in(conn, call, 'simulated_fixture', 'unexecuted', now)
            self.assertTrue(marked)
            self.assertTrue(ledger._settle_in(conn, call, 'ok', None, None, None, now))
            conn.execute(ATTEMPT_SQL, (trial_id, brain, call, now, IM._json(pointer), now, now))
            link = (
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
                link,
            )
            artifact_row = (
                trial_id,
                brain,
                1,
                self.contract['output']['path'],
                output_hash,
                len(output),
                now,
            )
            conn.execute(
                'INSERT INTO improvement_trial_artifacts VALUES(?,?,?,?,?,?,?)', artifact_row
            )
            result_row = (result_id, trial_id, brain, 1, pointer['result_hash'], report_blob, now)
            conn.execute('INSERT INTO improvement_trial_results VALUES(?,?,?,?,?,?,?)', result_row)

    def seed(self, verdict):
        """Write one labelled synthetic result per matrix cell; `verdict(variant, criterion_id)` picks."""
        ledger = CallLedger(self.store)
        for position in range(self.h.frozen['cell_count']):
            cell = P.matrix_cell(self.h.matrix, position)
            request = self.cell_request(cell, position)
            trial_id = f'it_feasibility_{position}'
            report, output, output_hash = self.fixture_report(trial_id, request, cell, verdict)
            self.store_cell(ledger, position, cell, request, report, output, output_hash)
        saved = self.reports.create(
            self.owner,
            self.h.comparison['id'],
            expected_generation=self.h.frozen['generation'],
            event_key='feasibility-tuning-report',
        )
        return saved, self.reports.read(self.owner, saved['report_id'])['summary']

    # --- owner actions -----------------------------------------------------------------

    def choose(self, choice, generation, key):
        ordinal = 1 if choice == 'candidate' else None
        return self.plans.select(
            self.owner,
            EXPERIMENT,
            choice,
            ordinal=ordinal,
            expected_generation=generation,
            event_key=key,
        )

    def apply(self, key='feasibility-apply'):
        return self.activations.apply(
            self.owner, self.candidate['candidate_id'], AGENT['slug'], event_key=key
        )

    def served_skill(self):
        context = turn_context.make('dashboard', la_chu=True, agent=dict(AGENT))
        token = turn_context.bind(context)
        try:
            content = IA.effective_skill_asset(self.root, self.skill.parent.name).content
        finally:
            turn_context.reset(token)
        return content

    def experiment_phase(self):
        with closing(self.store._conn()) as conn:
            row = conn.execute(
                "SELECT phase FROM improvement_experiments WHERE id='association-experiment'"
            ).fetchone()
        return row[0]

    def assert_canonical_and_nothing_active(self):
        self.assertEqual(self.served_skill(), self.canonical)
        self.assertEqual(self.activations.list(self.owner), [])

    # --- scenarios ---------------------------------------------------------------------

    def test_a_tuning_win_is_only_a_manual_trial_and_revert_brings_back_canonical(self):
        saved, summary = self.seed(self.baseline_misses_primary)
        tuning = summary['outcomes']['tuning']
        verdict = (summary['mechanical_verdict'], summary['selection_supported'])
        self.assertEqual(verdict, ('eligible', True))
        self.assertGreater(tuning['win'], 0)
        self.assertEqual(tuning['loss'], 0)
        self.assertEqual(summary['business_eligibility'], 'unverified')
        applied = self.apply()
        # Tuning eligibility only picks a candidate; it never clears one for release.
        self.assertEqual(applied['evidence_level'], 'manual_trial')
        self.assertEqual(applied['evidence']['reports'][0]['report_id'], saved['report_id'])
        overlay = self.assets.blobs.read(self.owner.brain_id, self.candidate['content_hash'])
        self.assertEqual(self.served_skill(), overlay)
        self.assertEqual(self.skill.read_bytes(), self.canonical)
        self.choose('candidate', saved['generation'], 'feasibility-select-candidate')
        self.activations.revert(
            self.owner,
            applied['activation_id'],
            expected_generation=1,
            event_key='feasibility-revert',
        )
        self.assertEqual(self.served_skill(), self.canonical)

    def test_a_tie_is_inconclusive_and_keeping_the_baseline_changes_nothing(self):
        saved, summary = self.seed(all_pass)
        self.assertEqual(summary['mechanical_verdict'], 'inconclusive')
        self.assertFalse(summary['selection_supported'])
        self.assertEqual(summary['outcomes']['tuning']['win'], 0)
        with self.assertRaises((PermissionError, IM.ConflictError)):
            self.choose('candidate', saved['generation'], 'feasibility-select-tie')
        self.choose('keep_base', saved['generation'], 'feasibility-keep-tie')
        self.assertIn(self.experiment_phase(), ('stopping', 'completed'))
        self.assert_canonical_and_nothing_active()

    def test_losing_a_required_criterion_is_rejected_for_apply_and_selection(self):
        saved, summary = self.seed(self.candidate_breaks_required)
        self.assertEqual(summary['mechanical_verdict'], 'rejected')
        self.assertGreater(summary['required_loss_count'], 0)
        with self.assertRaisesRegex(PermissionError, 'rejected'):
            self.apply()
        with self.assertRaises((PermissionError, IM.ConflictError)):
            self.choose('candidate', saved['generation'], 'feasibility-select-loss')
        self.choose('keep_base', saved['generation'], 'feasibility-keep-loss')
        self.assert_canonical_and_nothing_active()

    def test_keeping_the_baseline_shuts_apply_for_the_candidate(self):
        saved, _ = self.seed(all_pass)
        self.choose('keep_base', saved['generation'], 'feasibility-keep-then-apply')
        with self.assertRaisesRegex(PermissionError, 'closed'):
            self.apply()

    def test_a_rejection_published_after_apply_suspends_the_pointer(self):
        applied = self.apply('feasibility-apply-early')
        self.assertEqual(applied['evidence_level'], 'manual_trial')
        self.seed(self.candidate_breaks_required)
        suspended = [{'activation_id': applied['activation_id'], 'reason': 'candidate_rejected'}]
        self.assertEqual(self.activations.reconcile(self.owner), suspended)
        self.assertEqual(self.served_skill(), self.canonical)

    def test_each_outcome_leads_to_its_own_pilot_conclusion(self):
        import improvement_canary as CN

        canaries = CN.Canaries(self.activations)
        expectations = {
            'tie': (all_pass, 'equivalent'),
            'loss': (self.candidate_breaks_required, 'worse'),
        }
        for name, (verdict, conclusion) in expectations.items():
            with self.subTest(name=name):
                other = type(self)(self._testMethodName)
                other.setUp()
                self.addCleanup(other.doCleanups)
                saved, _ = other.seed(verdict)
                pilot = CN.Canaries(other.activations).pilot_report(other.owner, saved['report_id'])
                self.assertEqual(pilot['conclusion'], conclusion)
                self.assertEqual(pilot['business_eligibility'], 'unverified')
        saved, _ = self.seed(self.baseline_misses_primary)
        won = canaries.pilot_report(self.owner, saved['report_id'])
        # A tuning win picks a candidate; on its own it never concludes an improvement.
        self.assertEqual((won['conclusion'], won['kind']), ('insufficient_evidence', 'tuning'))
        self.assertGreater(won['wins'], 0)

    def test_unknown_cells_stay_counted_and_the_baseline_is_kept(self):
        saved, summary = self.seed(
            lambda variant, criterion: 'unknown' if variant == 'candidate' else 'pass'
        )
        tuning = summary['outcomes']['tuning']
        self.assertEqual(summary['mechanical_verdict'], 'inconclusive')
        self.assertFalse(summary['complete'])
        self.assertGreater(tuning['unknown'], 0)
        self.assertEqual(tuning['win'] + tuning['loss'], 0)
        self.choose('keep_base', saved['generation'], 'feasibility-keep-unknown')
        self.assertEqual(self.served_skill(), self.canonical)


if __name__ == '__main__':
    unittest.main()
