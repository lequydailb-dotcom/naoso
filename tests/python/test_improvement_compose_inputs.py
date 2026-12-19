"""Host composition inputs, over real SQL/Fernet storage and labelled storage controls.

The existing selection fixture provides synthetic availability during upstream historical
admission, and synthetic_storage_fixture provides completed result cells. Those are explicit
storage and lineage controls, never real native, account or business proof. Both A patches are
really staged; domain_process is set before arm 2 is staged. No compose operation, third
candidate or inherited pass is fabricated.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import json
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import improvement_cases as cases_module
import improvement_experiment_protocol as protocol
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_compose_protocol import render_compose_input
import test_improvement_experiment_selection as fixtures


DENIED = (PermissionError, IM.ConflictError, AssetUnavailable, ValueError)
EXPERIMENT = 'association-experiment'
COUNTED_TABLES = (
    'improvement_trials',
    'agent_calls',
    'improvement_skill_candidates',
    'improvement_comparisons',
    'improvement_comparison_reports',
    'improvement_qualification_claims',
    'improvement_case_exposures',
)
BLOB_KEYS = ('input_hash', 'input_blob_hash', 'basis_hash', 'basis_blob_hash')
CLEAR_FIRST_RESULT = "UPDATE improvement_trial_attempts SET result_json=NULL WHERE trial_id='it_technical_comparison_0'"


def by_exposure_key(rows):
    return {(row['brain_id'], row['fingerprint'], row['case_set_id']): row for row in rows}


class ComposeInputTests(unittest.TestCase):
    def setUp(self):
        # A missing implementation must fail before any expensive or private fixture work.
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_compose_inputs'),
            'Actual authenticated ComposeInputs host consumer is absent',
        )
        self.inputs_module = importlib.import_module('improvement_compose_inputs')
        self.fixture = fixtures.ExperimentSelectionTests()
        self.fixture.setUp()
        self.addCleanup(
            lambda: self.assertTrue(self.fixture.doCleanups(), 'Actual fixture cleanup failed')
        )
        self.lineage = self.fixture.h
        self.owner = self.fixture.owner
        self.assets = self.fixture.assets
        self.store = self.fixture.store
        self.plan_fixture = self.lineage.h
        self.plans = self.plan_fixture.plans()
        self.host_files = self.plan_fixture.f
        self.first = self.plan_fixture.h.candidate
        first_patch = json.loads(
            self.assets.blobs.read(self.owner.brain_id, self.first['patch_hash'])
        )
        self.original_patches = [first_patch]
        domain_patch = copy.deepcopy(first_patch)
        domain_patch.update(
            replacement='Retain owner rules.\nCheck the controlling source total twice.\n',
            angle='domain_process',
        )
        self.second = self.plan_fixture.authoring.stage(
            self.owner, EXPERIMENT, domain_patch, event_key='compose-input-domain-candidate'
        )
        self.original_patches.append(domain_patch)
        bound = self.plans.bind_arm(
            self.owner,
            EXPERIMENT,
            self.second['candidate_id'],
            self.second['edit_authority']['authority_id'],
            expected_generation=self.fixture.saved['generation'],
            event_key='compose-input-domain-arm',
        )
        frozen = self.plans.freeze(
            self.owner,
            EXPERIMENT,
            2,
            'tuning',
            expected_generation=bound['generation'],
            event_key='compose-input-domain-tuning',
        )
        with closing(self.store._conn()) as connection:
            row = connection.execute(
                'SELECT * FROM improvement_comparisons WHERE id=?', (frozen['comparison_id'],)
            ).fetchone()
            self.other_comparison = dict(row)
        matrix = json.loads(
            self.assets.blobs.read(self.owner.brain_id, self.other_comparison['matrix_blob_hash'])
        )
        domain_request = copy.deepcopy(self.lineage.request)
        domain_request['pins']['candidate_bundle_hash'] = bound['envelope_hash']
        domain_request['lineage'].update(
            comparison_id=self.other_comparison['id'],
            comparison_hash=protocol.comparison_hash(self.other_comparison),
            matrix_hash=self.other_comparison['matrix_hash'],
            arm_ordinal=2,
            arm_hash=bound['envelope_hash'],
            candidate_id=bound['candidate_id'],
        )
        with (
            patch.object(self.lineage, 'comparison', self.other_comparison),
            patch.object(self.lineage, 'matrix', matrix),
            patch.object(self.lineage, 'request', domain_request),
            patch.object(self.lineage, 'frozen', frozen),
        ):
            self.fixture.seed_technical_complete_cells(wins=True)
        self.other_saved = self.fixture.reports.create(
            self.owner,
            self.other_comparison['id'],
            expected_generation=frozen['generation'],
            event_key='compose-input-complete-domain-report',
        )
        for saved_report in (self.fixture.saved, self.other_saved):
            summary = self.fixture.reports.read(self.owner, saved_report['report_id'])['summary']
            self.assertTrue(summary['selection_supported'])
            self.assertEqual(summary['business_eligibility'], 'unverified')
        self.service = self.inputs_module.ComposeInputs(self.plans)
        self.generation = self.other_saved['generation']
        self.before = self.counts()

    def query(self, sql, params=()):
        with closing(self.store._conn()) as connection:
            return [dict(row) for row in connection.execute(sql, params)]

    def counts(self):
        with closing(self.store._conn()) as connection:
            return {
                table: connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in COUNTED_TABLES
            }

    def build(self, owner=None, generation=None):
        return self.service.build(
            self.owner if owner is None else owner,
            EXPERIMENT,
            expected_generation=self.generation if generation is None else generation,
        )

    def input_events(self):
        return self.query("SELECT * FROM improvement_events WHERE operation='compose_input'")

    def exposure_rows(self):
        return self.query(
            'SELECT * FROM improvement_case_exposures WHERE brain_id=? ORDER BY fingerprint,case_set_id',
            (self.owner.brain_id,),
        )

    def experiment_generation(self):
        return self.plans.records.get(self.owner, EXPERIMENT)['generation']

    def assert_no_publication(self):
        self.assertEqual(self.input_events(), [])
        self.assertEqual(self.counts(), self.before)
        self.assertEqual(self.experiment_generation(), self.generation)

    def tuning_family_keys(self):
        rows = self.query(
            'SELECT DISTINCT brain_id,fingerprint,case_set_id '
            "FROM improvement_case_families WHERE brain_id=? AND case_set_id=? AND split='tuning'",
            (self.owner.brain_id, self.lineage.value['case_set_id']),
        )
        return {(row['brain_id'], row['fingerprint'], row['case_set_id']) for row in rows}

    def drift_during_projection_write(self, drift):
        """Run build() while `drift` fires right after the projection blob is written."""
        real_write = self.assets.blobs.write
        drifted = []

        def write_then_drift(brain, raw):
            digest = real_write(brain, raw)
            if json.loads(raw).get('kind') == 'body_compose_projection' and not drifted:
                drift()
                drifted.append(True)
            return digest

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_drift),
            self.assertRaises(DENIED),
        ):
            self.build()
        self.assertEqual(drifted, [True])

    def test_exact_current_projection_encrypted_basis_idempotence_and_actual_upstream_consumer(
        self,
    ):
        # The historical A patch refs are empty; do not rewrite those immutable manifests to pretend
        # they cited trials that happened after authoring.
        self.assertEqual(
            [patch_value['evidence_refs'] for patch_value in self.original_patches], [[], []]
        )
        private_answers = {IM._hash(case['answer']) for case in self.plan_fixture.h.h.f.cases}
        real_read = self.assets.blobs.read
        exposures_before = self.exposure_rows()
        tuning_keys = self.tuning_family_keys()
        with (
            patch.object(self.assets.blobs, 'read', wraps=real_read) as reads,
            patch.object(
                cases_module.CaseStore,
                'evaluator_case',
                side_effect=AssertionError('No private evaluator read'),
            ),
        ):
            built = self.build()
        self.assertEqual(set(built), {'data', *BLOB_KEYS})
        projection = built['data']
        self.assertEqual(projection['kind'], 'body_compose_projection')
        self.assertEqual(projection['experiment_id'], EXPERIMENT)
        self.assertEqual(projection['context_id'], self.lineage.value['context_id'])
        self.assertEqual(projection['definition_hash'], IM._hash(self.lineage.value))
        self.assertEqual(
            projection['baseline']['content'].encode(), self.host_files.skill.read_bytes()
        )
        self.assertEqual(
            projection['public_contract'],
            cases_module.public_contract(self.plan_fixture.h.h.f.contract),
        )
        candidates = projection['candidates']
        self.assertEqual([candidate['patch'] for candidate in candidates], self.original_patches)
        self.assertEqual(
            [candidate['candidate_id'] for candidate in candidates],
            [self.first['candidate_id'], self.second['candidate_id']],
        )
        linked_trials = {
            row['trial_id']
            for row in self.query('SELECT trial_id FROM improvement_experiment_trial_links')
        }
        observations = [
            observation for group in projection['tuning'] for observation in group['observations']
        ]
        self.assertEqual({observation['ref']['id'] for observation in observations}, linked_trials)
        self.assertEqual(
            {observation['ref']['kind'] for observation in observations}, {'tuning_trial'}
        )
        self.assertEqual(
            {group['variant'] for group in projection['tuning']},
            {'base', self.first['candidate_id'], self.second['candidate_id']},
        )
        rendered = json.loads(render_compose_input(projection))
        self.assertEqual(rendered['evidence_projection'], projection)
        self.assertIn('checkpoint 1 of 1', rendered['upstream_method'])
        self.assertEqual(built['input_hash'], IM._hash(projection))
        self.assertEqual(built['input_blob_hash'], built['input_hash'])
        self.assertEqual(
            json.loads(real_read(self.owner.brain_id, built['input_blob_hash'])), projection
        )
        basis = json.loads(real_read(self.owner.brain_id, built['basis_blob_hash']))
        self.assertEqual(IM._hash(basis), built['basis_hash'])
        self.assertEqual(built['basis_blob_hash'], built['basis_hash'])
        digests_read = {call.args[1] for call in reads.call_args_list}
        self.assertFalse(private_answers & digests_read)
        for serialized in (
            json.dumps(projection),
            json.dumps(basis),
            json.dumps(self.input_events()),
        ):
            self.assertNotIn('private-owner-answer-', serialized)
        projection_text = json.dumps(projection)
        self.assertIn('technical-baseline', projection_text)
        self.assertIn('technical-candidate', projection_text)
        self.assertEqual(len(self.input_events()), 1)
        metadata = json.loads(self.input_events()[0]['result_json'])
        self.assertEqual(metadata, {key: built[key] for key in BLOB_KEYS})
        for key in ('input_blob_hash', 'basis_blob_hash'):
            stored = self.assets.blobs._path(self.owner.brain_id, built[key]).read_bytes()
            self.assertTrue(stored.startswith(b'enc:'))
        exposures = self.exposure_rows()
        old_by_key = by_exposure_key(exposures_before)
        now_by_key = by_exposure_key(exposures)
        self.assertEqual(
            set(now_by_key),
            set(old_by_key) | tuning_keys,
            'exact tuning exposures, no extra holdout families',
        )
        self.assertEqual(
            {key: now_by_key[key] for key in old_by_key},
            old_by_key,
            'preserve old exposure timestamps/history',
        )
        self.assertEqual(self.build(), built)
        self.assertEqual(
            self.exposure_rows(), exposures, 'replay cannot duplicate or refresh exposure'
        )
        self.assertEqual(len(self.input_events()), 1)
        self.assertEqual(
            self.counts(), {**self.before, 'improvement_case_exposures': len(exposures)}
        )
        self.assertEqual(self.experiment_generation(), self.generation)

    def test_latest_incomplete_tuning_report_cannot_be_replaced_with_older_supported_report(self):
        with self.store._Tx(self.store) as connection:
            connection.execute(CLEAR_FIRST_RESULT)
        newer = self.fixture.reports.create(
            self.owner,
            self.lineage.comparison['id'],
            expected_generation=self.generation,
            event_key='compose-input-newest-incomplete',
        )
        with self.assertRaises(DENIED):
            self.build(generation=newer['generation'])
        self.assertEqual(self.input_events(), [])
        reports_before = self.before['improvement_comparison_reports']
        self.assertEqual(self.counts()['improvement_comparison_reports'], reports_before + 1)

    def test_only_current_owner_brain_and_exact_policy_can_build(self):
        for principal in (self.host_files.other, replace(self.owner, kind='agent', id='model')):
            with self.subTest(principal=principal), self.assertRaises(DENIED):
                self.build(owner=principal)
        policy = self.assets.get_policy(self.owner)
        self.assets.set_policy(
            self.owner,
            'off',
            expected_version=policy['version'],
            event_key='compose-input-policy-off',
        )
        with self.assertRaises(DENIED):
            self.build()
        self.assert_no_publication()

    def test_late_actual_attempt_pointer_drift_during_input_blob_write_refuses_publication(self):
        def clear_attempt_result():
            with self.store._Tx(self.store) as connection:
                connection.execute(CLEAR_FIRST_RESULT)

        self.drift_during_projection_write(clear_attempt_result)
        self.assert_no_publication()

    def test_late_canonical_source_drift_during_input_blob_write_refuses_publication(self):
        def rewrite_protected_source():
            self.host_files.protected.write_bytes(
                b'Owner instructions changed after input projection.\n'
            )

        self.drift_during_projection_write(rewrite_protected_source)
        self.assert_no_publication()

    def test_replay_after_real_context_revocation_refuses_and_preserves_encrypted_history(self):
        built = self.build()
        events_before = self.input_events()
        counts_before = self.counts()
        exposures = self.exposure_rows()
        self.plan_fixture.host.revoke(
            self.owner, EXPERIMENT, expected_generation=1, event_key='compose-input-revoke-context'
        )
        with self.assertRaises(DENIED):
            self.build()
        self.assertEqual(self.input_events(), events_before)
        stored_input = json.loads(
            self.assets.blobs.read(self.owner.brain_id, built['input_blob_hash'])
        )
        self.assertEqual(stored_input, built['data'])
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.exposure_rows(), exposures)

    def test_unanchored_engineering_domain_marker_cannot_publish_or_replay_input(self):
        # A deliberately invalid, unanchored negative marker; not an invented valid qualification
        # session or native result. A categorical refusal is required.
        with self.store._Tx(self.store) as connection:
            self.assets._event(
                connection,
                self.owner,
                'native-qualification:' + 'a' * 64,
                'native_qualification_session',
                {'run_hash': 'a' * 64},
                {'unanchored_control_fixture': True},
            )
        with self.assertRaisesRegex(PermissionError, 'qualification_store_anchor_required'):
            self.build()
        self.assert_no_publication()


if __name__ == '__main__':
    unittest.main()
