"""Real SQL, Fernet and source owners; synthetic fixtures say nothing about native readiness."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_store as improvement_store_mod
from improvement_blobs import AssetUnavailable
from improvement_trial_context import ContextSource, capture_context
from improvement_trial_semantics import capture_semantics
import test_improvement_host_snapshots as source_module
import test_improvement_preparation as fixture_module
import test_improvement_experiment_selection as selection_module
import test_improvement_improver_inputs as prepared_module
from test_improvement_recipe_archive import semantic_capture, traced_selection_cells

import test_improvement_composed_arms as composed


class RecipeComposedTests(unittest.IsolatedAsyncioTestCase):
    new_fixture = composed.ComposedArmTests.new_fixture
    close_services = composed.ComposedArmTests.close_services
    output = composed.ComposedArmTests.output
    adapter = composed.ComposedArmTests.adapter
    service = composed.ComposedArmTests.service
    compose = composed.ComposedArmTests.compose
    rows = composed.ComposedArmTests.rows
    published = composed.ComposedArmTests.published
    generation = composed.ComposedArmTests.generation
    setUp = composed.ComposedArmTests.setUp
    exact_diff = composed.ComposedArmTests.exact_diff
    bind = composed.ComposedArmTests.bind
    frozen = composed.ComposedArmTests.frozen
    semantic = composed.ComposedArmTests.semantic
    semantic_adapter = composed.ComposedArmTests.semantic_adapter

    async def test_typed_three_actual_independent_semantic_view_pair_archives_own_v4_refs(self):
        import improvement_claude as native
        from improvement_native_formats import input_version as actual_input_version
        from improvement_comparison_results import ComparisonResults
        from improvement_comparison_schedule import ComparisonSchedule
        from improvement_recipe_archive import RecipeArchive
        from improvement_trial_runner import TrialRunner
        from improvement_view_admission import ViewExperimentAdmission
        from improvement_view_lineage import load_view_lineage
        from improvement_views import EffectiveViews

        # Controls for parent cells and the synthetic operation packets stay as
        # labelled. New v4 cells run on genuine Trial, Call, Runner, Results and trace owners.
        with (
            patch.object(source_module.HostSnapshotTests, 'context_capture', semantic_capture),
            patch.object(
                selection_module.ExperimentSelectionTests,
                'seed_technical_complete_cells',
                traced_selection_cells,
            ),
        ):
            await self.published()
        bound = self.bind(self.exact_diff())
        locked = self.frozen(bound)
        semantic = self.semantic()
        reviewed = await semantic.review(
            self.owner,
            self.candidate['id'],
            expected_generation=self.generation(),
            event_key='recipe-typed-three-independent-semantic',
        )
        proof_data = semantic.current_evidence(self.owner, self.candidate['id'])
        self.assertEqual(proof_data['verdict'], 'unknown')
        views = EffectiveViews(self.plans, semantic)
        meta = views.freeze_comparison(
            self.owner,
            locked['comparison_id'],
            expected_generation=self.generation(),
            event_key='recipe-typed-three-independent-views',
        )
        self.trials, self.executed, self.closed, self.workspaces = (
            self.plans.admission.trials,
            0,
            0,
            {},
        )
        admission = ViewExperimentAdmission(
            self.plans, views, ComparisonSchedule(self.plans, self.trials)
        )
        observed_value = []
        # Operation2 is the labelled storage control for semantics. Its trials keep
        # the legacy view input3 of this synthetic profile, while their effective-view
        # request and result lineage is v4, as in ViewExecutionTests.
        with patch(
            'improvement_native_formats.input_version',
            side_effect=lambda pin, surface: 2
            if surface == 'operation'
            else actual_input_version(pin, surface),
        ):
            for offset in (0, 1):
                with patch.object(
                    native.ClaudeTrialAdapter,
                    'verify',
                    return_value={'supported': True, 'capability_hash': 'd' * 64},
                ):
                    accepted = admission.admit_next(
                        self.owner,
                        self.saved['experiment_id'],
                        locked['comparison_id'],
                        expected_generation=self.generation(),
                        event_key='recipe-typed-three-owned-v4-' + str(offset),
                    )
                exec_runner = TrialRunner(
                    self.trials,
                    context_loader=self.execution.host.context_loader,
                    live_guard=self.execution.host.live_guard,
                    adapter_factory=lambda *positional,
                    **named: view_execution.ViewExecutionTests.view_adapter_factory(
                        self, *positional, **named
                    ),
                )
                outcome = await exec_runner.run(self.owner, accepted.trial_id)
                self.assertEqual(outcome['status'], 'completed', outcome)
                self.assertEqual(outcome['result']['version'], 4)
                self.assertNotEqual(outcome['result']['verdict'], 'pass')
                observed_value.append(accepted.trial_id)
                with closing(self.store._conn()) as conn:
                    evidence_blob = load_view_lineage(
                        conn,
                        self.owner.brain_id,
                        accepted.request,
                        blobs=self.assets.blobs,
                        current=False,
                        require_link=True,
                        trial_id=accepted.trial_id,
                    )
                    self.assertEqual(evidence_blob['arm']['ordinal'], 3)
                    self.assertEqual(
                        evidence_blob['view']['manifest_hash'],
                        accepted.request['view']['view_hash'],
                    )
                self.assertEqual(accepted.request['view']['binding_hash'], meta['binding_hash'])
        comparison = ComparisonResults(self.plans).create(
            self.owner,
            locked['comparison_id'],
            expected_generation=self.generation(),
            event_key='recipe-typed-three-own-report',
        )
        verdict = {
            'kind': 'procedure',
            'cue': 'When checking composed view totals',
            'procedure': 'Check the controlling subtotal.',
            'applicability': [],
            'exclusions': [],
            'expires_at': time.time() + 4000000,
        }
        persisted = RecipeArchive(self.plans).capture(
            self.owner,
            self.saved['experiment_id'],
            self.candidate['id'],
            verdict,
            expected_generation=self.generation(),
            expected_context_generation=1,
            event_key='recipe-typed-three-view-capture',
        )
        spec = json.loads(self.assets.blobs.read(self.owner.brain_id, persisted['manifest_hash']))
        self.assertEqual(spec['source_basis']['candidate']['ordinal'], 3)
        self.assertEqual(spec['comparison']['report_id'], comparison['report_id'])
        self.assertEqual(spec['verdict'], 'confounded')
        self.assertEqual(spec['confidence_basis']['transfer'], 'unverified')
        self.assertFalse(spec['confidence_basis']['business_proof'])
        with closing(self.store._conn()) as conn:
            references = [
                dict(db_row)
                for db_row in conn.execute(
                    'SELECT * FROM improvement_recipe_trial_refs ORDER BY position'
                )
            ]
            self.assertEqual(len(references), len(spec['trial_refs']))
            for offset, pin in enumerate(spec['trial_refs']):
                self.assertEqual(
                    references[offset],
                    {
                        'recipe_id': persisted['recipe_id'],
                        'brain_id': self.owner.brain_id,
                        'position': offset,
                        **{
                            lookup_key: item_value
                            for lookup_key, item_value in pin.items()
                            if lookup_key != 'request_hash'
                        },
                    },
                )
            self.assertTrue(
                set(observed_value) <= {reference['trial_id'] for reference in spec['trial_refs']}
            )
            self.assertEqual(
                conn.execute(
                    'SELECT count(*) FROM improvement_view_trial_links WHERE comparison_id=?',
                    (locked['comparison_id'],),
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute(
                    'SELECT semantic_receipt_id FROM improvement_comparison_views WHERE comparison_id=?',
                    (locked['comparison_id'],),
                ).fetchone()[0],
                reviewed['receipt_id'],
            )

    async def test_conflicting_required_parent_result_pins_decline_all_recipe_publication(self):
        # Without the check for conflicting pins, one of these two required
        # historical results would be chosen and a recipe published wrongly.
        from improvement_recipe_archive import RecipeArchive
        from improvement_comparison_results import ComparisonResults
        from improvement_trial_results import TrialResults

        with (
            patch.object(source_module.HostSnapshotTests, 'context_capture', semantic_capture),
            patch.object(
                selection_module.ExperimentSelectionTests,
                'seed_technical_complete_cells',
                traced_selection_cells,
            ),
        ):
            await self.published()
        bundle = RecipeArchive(self.plans)
        summaries = ComparisonResults(self.plans)
        publication_record = self.rows('improvement_compositions')[-1]
        foundation = json.loads(
            self.assets.blobs.read(self.owner.brain_id, publication_record['basis_hash'])
        )
        original_ref = foundation['report_refs'][0]
        pristine = summaries.read(self.owner, original_ref['id'])
        with closing(self.store._conn()) as conn:
            outcome = dict(
                conn.execute(
                    'SELECT * FROM improvement_trial_results WHERE id=?',
                    (pristine['result_refs'][0][1],),
                ).fetchone()
            )
        trials = self.plans.admission.trials
        present = trials.get(self.owner, outcome['trial_id'])
        TrialResults(trials).reevaluate(
            self.owner,
            outcome['trial_id'],
            outcome['attempt'],
            expected_generation=present['generation'],
            event_key='duplicate-pin-owner-recheck',
            checker_registry={},
        )
        fresher = summaries.create(
            self.owner,
            pristine['comparison_id'],
            expected_generation=self.generation(),
            event_key='duplicate-pin-new-parent-report',
        )
        revised = summaries.read(self.owner, fresher['report_id'])
        old_pin, new_pin = pristine['result_refs'][0], revised['result_refs'][0]
        self.assertEqual(old_pin[0], new_pin[0])
        self.assertNotEqual(old_pin[1:], new_pin[1:])
        with closing(self.store._conn()) as conn:
            mandatory = [
                dict(
                    conn.execute(
                        'SELECT * FROM improvement_trial_results WHERE id=?', (anchor[1],)
                    ).fetchone()
                )
                for anchor in (old_pin, new_pin)
            ]
            occurrence = dict(
                conn.execute(
                    "SELECT * FROM improvement_events WHERE operation='comparison_report' "
                    "AND event_key='duplicate-pin-new-parent-report'"
                ).fetchone()
            )
            consent = dict(
                conn.execute(
                    "SELECT * FROM improvement_events WHERE operation='compose_authorize' "
                    "AND json_extract(result_json,'$.authorization_id')=?",
                    (publication_record['authorization_id'],),
                ).fetchone()
            )
        self.assertEqual(
            [(db_row['trial_id'], db_row['attempt']) for db_row in mandatory],
            [(outcome['trial_id'], outcome['attempt'])] * 2,
        )
        self.assertNotEqual(mandatory[0]['result_hash'], mandatory[1]['result_hash'])
        for db_row in mandatory:
            summary = TrialResults(trials).read(
                self.owner, db_row['trial_id'], db_row['attempt'], result_id=db_row['id']
            )
            self.assertEqual(improvement_store_mod._hash(summary), db_row['result_hash'])

        # A normal composer cannot ask for histories of conflicting parents.
        # This forensic storage fixture keeps both immutable reports and their
        # publication events, but corrupts the basis so that both are needed.
        # Its hash links are re-bound so that authentication of the proposal succeeds first;
        # no reader, evidence normalizer, source guard or result gets replaced.
        foundation['report_refs'] = [
            original_ref,
            {
                'id': fresher['report_id'],
                'report_hash': fresher['report_hash'],
                'publication_id': occurrence['id'],
            },
        ]
        basis_hash = self.assets.blobs.write(
            self.owner.brain_id, improvement_store_mod._json(foundation).encode('utf-8')
        )
        decisions = json.loads(
            self.assets.blobs.read(self.owner.brain_id, publication_record['decisions_blob_hash'])
        )
        decisions['basis_hash'] = basis_hash
        decisions_hash = self.assets.blobs.write(
            self.owner.brain_id, improvement_store_mod._json(decisions).encode('utf-8')
        )
        meta = json.loads(consent['result_json'])
        meta['basis_hash'] = basis_hash
        tables = (
            'improvement_compositions',
            'improvement_compose_authorizations',
            'improvement_events',
        )
        with self.store._Tx(self.store) as conn:
            triggers = list(
                conn.execute(
                    "SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                    'AND tbl_name IN (?,?,?)',
                    tables,
                )
            )
            for cause in triggers:
                conn.execute('DROP TRIGGER ' + cause['name'])
            conn.execute(
                'UPDATE improvement_compositions SET basis_hash=?,decisions_hash=?,decisions_blob_hash=? WHERE id=?',
                (basis_hash, decisions_hash, decisions_hash, publication_record['id']),
            )
            conn.execute(
                'UPDATE improvement_compose_authorizations SET basis_hash=? WHERE id=?',
                (basis_hash, publication_record['authorization_id']),
            )
            conn.execute(
                'UPDATE improvement_events SET result_json=? WHERE id=?',
                (improvement_store_mod._json(meta), consent['id']),
            )
            for cause in triggers:
                conn.execute(cause['sql'])
        with closing(self.store._conn()) as conn:
            condition = self.plans.authoring._state(
                conn,
                self.owner,
                self.candidate['experiment_id'],
                self.candidate['target_id'],
                self.candidate['base_revision_id'],
                self.candidate['base_hash'],
            )
            seen, unparsed = self.plans.authoring.observe(self.owner, condition['target'])
            proposal = self.plans.authoring.read_proposal(
                conn, self.owner, self.candidate, condition, seen, unparsed
            )
            self.assertEqual(proposal['provenance']['composition_id'], publication_record['id'])
        verdict = {
            'kind': 'procedure',
            'cue': 'When checking composed totals',
            'procedure': 'Check the controlling subtotal.',
            'applicability': [],
            'exclusions': [],
            'expires_at': time.time() + 4000000,
        }
        with self.assertRaisesRegex(
            improvement_store_mod.ConflictError, '^recipe_conflicting_trial_pins$'
        ):
            bundle.capture(
                self.owner,
                'association-experiment',
                self.candidate['id'],
                verdict,
                expected_generation=self.generation(),
                expected_context_generation=1,
                event_key='archive-conflicting-parent-pins',
            )
        for relation in (
            'improvement_recipes',
            'improvement_recipe_states',
            'improvement_recipe_trial_refs',
        ):
            self.assertEqual(self.rows(relation), [], relation)
        self.assertFalse(
            [
                db_row
                for db_row in self.rows('improvement_events')
                if db_row['operation'] == 'recipe_capture'
            ]
        )

    async def test_typed_three_holds_actual_composed_provenance_and_own_tuning_refs(self):
        # The publisher in place uses labelled synthetic adapters and availability;
        # consent, encrypted inputs, operation and result owners and candidates all run.
        with (
            patch.object(source_module.HostSnapshotTests, 'context_capture', semantic_capture),
            patch.object(
                selection_module.ExperimentSelectionTests,
                'seed_technical_complete_cells',
                traced_selection_cells,
            ),
        ):
            await self.published()
        from improvement_recipe_archive import RecipeArchive

        verdict = {
            'kind': 'procedure',
            'cue': 'When checking composed totals',
            'procedure': 'Check each controlling subtotal.',
            'applicability': [],
            'exclusions': [],
            'expires_at': time.time() + 4000000,
        }
        persisted = RecipeArchive(self.plans).capture(
            self.owner,
            'association-experiment',
            self.candidate['id'],
            verdict,
            expected_generation=self.generation(),
            expected_context_generation=1,
            event_key='archive-actual-typed-three',
        )
        spec = json.loads(self.assets.blobs.read(self.owner.brain_id, persisted['manifest_hash']))
        self.assertEqual(spec['source_basis']['candidate']['ordinal'], 3)
        self.assertEqual(spec['provenance_hash'], self.candidate['provenance_hash'])
        self.assertEqual(spec['verdict'], 'untested')
        self.assertIsNone(spec['comparison'])
        self.assertTrue(spec['source_basis']['candidate_evidence_refs'])

    async def test_changed_composed_basis_report_publication_and_tardy_parent_trace_decline(self):
        from improvement_recipe_archive import RecipeArchive
        from improvement_trial_evidence import _packet

        with (
            patch.object(source_module.HostSnapshotTests, 'context_capture', semantic_capture),
            patch.object(
                selection_module.ExperimentSelectionTests,
                'seed_technical_complete_cells',
                traced_selection_cells,
            ),
        ):
            await self.published()
        bundle = RecipeArchive(self.plans)
        verdict = {
            'kind': 'procedure',
            'cue': 'When checking composed totals',
            'procedure': 'Check the controlling subtotal.',
            'applicability': [],
            'exclusions': [],
            'expires_at': time.time() + 4000000,
        }

        def capture():
            return bundle.capture(
                self.owner,
                'association-experiment',
                self.candidate['id'],
                verdict,
                expected_generation=self.generation(),
                expected_context_generation=1,
                event_key='archive-damaged-composition',
            )

        publication_record = self.rows('improvement_compositions')[-1]
        foundation = json.loads(
            self.assets.blobs.read(self.owner.brain_id, publication_record['basis_hash'])
        )
        ancestor = foundation['report_refs'][0]
        for checksum in (publication_record['basis_hash'], ancestor['report_hash']):
            file_path = self.assets.blobs._path(self.owner.brain_id, checksum)
            ciphertext = file_path.read_bytes()
            try:
                file_path.write_bytes(b'enc:damaged-synthetic-storage')
                with self.assertRaises((AssetUnavailable, ValueError)):
                    capture()
            finally:
                file_path.write_bytes(ciphertext)
        # Forensic corruption fixture only: put the original SQL trigger back before
        # reading and the event back afterwards. Production history is neither rewritten
        # nor used to make any positive test pass.
        repo_store = self.assets.store
        with closing(repo_store._conn()) as conn:
            occurrence = dict(
                conn.execute(
                    'SELECT * FROM improvement_events WHERE id=?', (ancestor['publication_id'],)
                ).fetchone()
            )
            cause = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='improvement_events_update'"
            ).fetchone()[0]
        broken = json.loads(occurrence['result_json'])
        broken['report_hash'] = '0' * 64

        def event_json(raw):
            with repo_store._Tx(repo_store) as conn:
                conn.execute('DROP TRIGGER improvement_events_update')
                conn.execute(
                    'UPDATE improvement_events SET result_json=? WHERE id=?',
                    (raw, occurrence['id']),
                )
                conn.execute(cause)

        try:
            event_json(improvement_store_mod._json(broken))
            with self.assertRaises(
                (AssetUnavailable, PermissionError, improvement_store_mod.ConflictError)
            ):
                capture()
        finally:
            event_json(occurrence['result_json'])
        summary = self.plans.authoring.blobs.read(self.owner.brain_id, ancestor['report_hash'])
        references = json.loads(summary)['result_refs']
        with closing(repo_store._conn()) as conn:
            subproc = dict(
                conn.execute(
                    'SELECT * FROM improvement_trial_results WHERE id=?', (references[-1][1],)
                ).fetchone()
            )
        frame, raw = _packet(
            {
                'version': 1,
                'sequence': 2,
                'type': 'worker_error',
                'reason': 'late_parent_storage_observation',
                'error_type': 'SyntheticFixture',
            }
        )
        checksum = self.assets.blobs.write(self.owner.brain_id, raw)
        do_write, injected = self.assets.blobs.write, False

        def tardy(brain, raw):
            nonlocal injected
            outcome = do_write(brain, raw)
            if not injected:
                injected = True
                with repo_store._Tx(repo_store) as conn:
                    conn.execute(
                        'INSERT INTO improvement_trial_observations VALUES(?,?,1,2,?,?,?,1,?)',
                        (
                            subproc['trial_id'],
                            brain,
                            'worker_error',
                            checksum,
                            improvement_store_mod._json([checksum]),
                            time.time(),
                        ),
                    )
            return outcome

        with (
            patch.object(self.assets.blobs, 'write', side_effect=tardy),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            capture()
        self.assertEqual(self.rows('improvement_recipes'), [])
        self.assertFalse(
            [
                db_row
                for db_row in self.rows('improvement_events')
                if db_row['operation'] == 'recipe_capture'
            ]
        )
