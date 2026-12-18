"""Host compose inputs built over real SQL/Fernet storage with clearly labelled storage controls.

The selection fixture reused here provides synthetic availability during upstream historical
admission and completed result cells marked synthetic_storage_fixture. They are explicit storage
and lineage controls, never real native, account or business proof. Both A patches are really
staged, domain_process is set before arm 2 is staged, and nothing fabricates a compose operation,
a third candidate or an inherited pass.

test_improvement_compose_input_races and test_improvement_compose_permissions build on
ComposeInputTests and DENIED, so the class, its helpers and attribute names stay fixed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib
import importlib.util
import json
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import improvement_cases as IC
import improvement_comparison_results as C
import improvement_experiment_protocol as P
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_compose_protocol import render_compose_input
import test_improvement_experiment_selection as scaffolds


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
STORED_HASH_KEYS = ('input_hash', 'input_blob_hash', 'basis_hash', 'basis_blob_hash')
CLEAR_FIRST_RESULT = (
    'UPDATE improvement_trial_attempts SET result_json=NULL '
    "WHERE trial_id='it_technical_comparison_0'"
)


def by_exposure_key(rows):
    return {(row['brain_id'], row['fingerprint'], row['case_set_id']): row for row in rows}


class ComposeInputTests(unittest.TestCase):
    def setUp(self):
        # A missing implementation must fail here, before the costly private fixture work.
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_compose_inputs'),
            'Actual authenticated ComposeInputs host consumer is absent',
        )
        self.inputs_module = importlib.import_module('improvement_compose_inputs')
        self.fixture = scaffolds.ExperimentSelectionTests()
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
        self.initial = self.plan_fixture.h.candidate
        first_patch = json.loads(self.read_blob(self.initial['patch_hash']))
        second_patch = copy.deepcopy(first_patch)
        second_patch.update(
            replacement='Retain owner rules.\nCheck the controlling source total twice.\n',
            angle='domain_process',
        )
        self.second = self.plan_fixture.authoring.stage(
            self.owner, EXPERIMENT, second_patch, event_key='compose-input-domain-candidate'
        )
        self.untouched_patches = [first_patch, second_patch]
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
        self.seed_second_arm_results(bound, frozen)
        self.other_stored = self.fixture.reports.create(
            self.owner,
            self.other_comparison['id'],
            expected_generation=frozen['generation'],
            event_key='compose-input-complete-domain-report',
        )
        # Both reports support a selection, and neither claims business eligibility.
        for stored in (self.fixture.saved, self.other_stored):
            summary = self.fixture.reports.read(self.owner, stored['report_id'])['summary']
            self.assertTrue(summary['selection_supported'])
            self.assertEqual(summary['business_eligibility'], 'unverified')
        self.service = self.inputs_module.ComposeInputs(self.plans)
        self.generation = self.other_stored['generation']
        self.before = self.counts()

    def read_blob(self, digest):
        return self.assets.blobs.read(self.owner.brain_id, digest)

    def seed_second_arm_results(self, bound, frozen):
        """Point the lineage fixture at arm 2's comparison and seed its completed cells."""
        with closing(self.store._conn()) as connection:
            self.other_comparison = dict(
                connection.execute(
                    'SELECT * FROM improvement_comparisons WHERE id=?', (frozen['comparison_id'],)
                ).fetchone()
            )
        matrix = json.loads(self.read_blob(self.other_comparison['matrix_blob_hash']))
        request = copy.deepcopy(self.lineage.request)
        request['pins']['candidate_bundle_hash'] = bound['envelope_hash']
        request['lineage'].update(
            comparison_id=self.other_comparison['id'],
            comparison_hash=P.comparison_hash(self.other_comparison),
            matrix_hash=self.other_comparison['matrix_hash'],
            arm_ordinal=2,
            arm_hash=bound['envelope_hash'],
            candidate_id=bound['candidate_id'],
        )
        with (
            patch.object(self.lineage, 'comparison', self.other_comparison),
            patch.object(self.lineage, 'matrix', matrix),
            patch.object(self.lineage, 'request', request),
            patch.object(self.lineage, 'frozen', frozen),
        ):
            self.fixture.seed_technical_complete_cells(wins=True)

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

    def select_rows(self, query, params=()):
        with closing(self.store._conn()) as connection:
            return [dict(row) for row in connection.execute(query, params)]

    def input_events(self):
        return self.select_rows("SELECT * FROM improvement_events WHERE operation='compose_input'")

    def exposure_rows(self):
        return self.select_rows(
            'SELECT * FROM improvement_case_exposures WHERE brain_id=? '
            'ORDER BY fingerprint,case_set_id',
            (self.owner.brain_id,),
        )

    def experiment_generation(self):
        return self.plans.records.get(self.owner, EXPERIMENT)['generation']

    def assert_no_publication(self):
        self.assertEqual(self.input_events(), [])
        self.assertEqual(self.counts(), self.before)
        self.assertEqual(self.experiment_generation(), self.generation)

    def build_with_late_change(self, change):
        """Build, running `change` right after the projection blob is written; expect refusal."""
        real_write = self.assets.blobs.write
        changed = []

        def write_then_change(brain, raw):
            digest = real_write(brain, raw)
            if json.loads(raw).get('kind') == 'body_compose_projection' and not changed:
                change()
                changed.append(True)
            return digest

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_change),
            self.assertRaises(DENIED),
        ):
            self.build()
        self.assertEqual(changed, [True])
        self.assert_no_publication()

    def clear_first_result(self):
        with self.store._Tx(self.store) as connection:
            connection.execute(CLEAR_FIRST_RESULT)

    def test_exact_current_projection_encrypted_basis_idempotence_and_actual_upstream_consumer(
        self,
    ):
        # The historical A patches cite no evidence. Those immutable manifests are not rewritten
        # to pretend they cited trials that ran after they were authored.
        self.assertEqual([item['evidence_refs'] for item in self.untouched_patches], [[], []])
        answer_hashes = {IM._hash(case['answer']) for case in self.plan_fixture.h.h.f.cases}
        real_read = self.assets.blobs.read
        exposures_before = self.exposure_rows()
        tuning_keys = {
            (row['brain_id'], row['fingerprint'], row['case_set_id'])
            for row in self.select_rows(
                'SELECT DISTINCT brain_id,fingerprint,case_set_id '
                "FROM improvement_case_families WHERE brain_id=? AND case_set_id=? AND split='tuning'",
                (self.owner.brain_id, self.lineage.value['case_set_id']),
            )
        }
        with (
            patch.object(self.assets.blobs, 'read', wraps=real_read) as reads,
            patch.object(
                IC.CaseStore,
                'evaluator_case',
                side_effect=AssertionError('No private evaluator read'),
            ),
        ):
            stored = self.build()
        self.assertEqual(set(stored), {'data', *STORED_HASH_KEYS})
        data = stored['data']
        self.assertEqual(data['kind'], 'body_compose_projection')
        self.assertEqual(data['experiment_id'], EXPERIMENT)
        self.assertEqual(data['context_id'], self.lineage.value['context_id'])
        self.assertEqual(data['definition_hash'], IM._hash(self.lineage.value))
        self.assertEqual(data['baseline']['content'].encode(), self.host_files.skill.read_bytes())
        self.assertEqual(
            data['public_contract'], IC.public_contract(self.plan_fixture.h.h.f.contract)
        )
        candidates = data['candidates']
        self.assertEqual([item['patch'] for item in candidates], self.untouched_patches)
        self.assertEqual(
            [item['candidate_id'] for item in candidates],
            [self.initial['candidate_id'], self.second['candidate_id']],
        )
        linked_trials = {
            row['trial_id']
            for row in self.select_rows('SELECT trial_id FROM improvement_experiment_trial_links')
        }
        observations = [item for group in data['tuning'] for item in group['observations']]
        self.assertEqual({item['ref']['id'] for item in observations}, linked_trials)
        self.assertEqual({item['ref']['kind'] for item in observations}, {'tuning_trial'})
        self.assertEqual(
            {group['variant'] for group in data['tuning']},
            {'base', self.initial['candidate_id'], self.second['candidate_id']},
        )
        rendered = json.loads(render_compose_input(data))
        self.assertEqual(rendered['evidence_projection'], data)
        self.assertIn('checkpoint 1 of 1', rendered['upstream_method'])
        # Both blobs are content addressed by the hash of what they hold.
        self.assertEqual(stored['input_hash'], IM._hash(data))
        self.assertEqual(stored['input_blob_hash'], stored['input_hash'])
        self.assertEqual(
            json.loads(real_read(self.owner.brain_id, stored['input_blob_hash'])), data
        )
        basis = json.loads(real_read(self.owner.brain_id, stored['basis_blob_hash']))
        self.assertEqual(IM._hash(basis), stored['basis_hash'])
        self.assertEqual(stored['basis_blob_hash'], stored['basis_hash'])
        # No private answer was read or copied anywhere.
        self.assertFalse(answer_hashes & {call.args[1] for call in reads.call_args_list})
        for raw in (json.dumps(data), json.dumps(basis), json.dumps(self.input_events())):
            self.assertNotIn('private-owner-answer-', raw)
        self.assertIn('technical-baseline', json.dumps(data))
        self.assertIn('technical-candidate', json.dumps(data))
        self.assertEqual(len(self.input_events()), 1)
        event_result = json.loads(self.input_events()[0]['result_json'])
        self.assertEqual(event_result, {key: stored[key] for key in STORED_HASH_KEYS})
        for key in ('input_blob_hash', 'basis_blob_hash'):
            on_disk = self.assets.blobs._path(self.owner.brain_id, stored[key]).read_bytes()
            self.assertTrue(on_disk.startswith(b'enc:'))
        exposures = self.exposure_rows()
        before_by_key = by_exposure_key(exposures_before)
        after_by_key = by_exposure_key(exposures)
        self.assertEqual(
            set(after_by_key),
            set(before_by_key) | tuning_keys,
            'exact tuning exposures, no extra holdout families',
        )
        self.assertEqual(
            {key: after_by_key[key] for key in before_by_key},
            before_by_key,
            'preserve old exposure timestamps/history',
        )
        # A replay returns the same record and changes nothing.
        self.assertEqual(self.build(), stored)
        self.assertEqual(
            self.exposure_rows(), exposures, 'replay cannot duplicate or refresh exposure'
        )
        self.assertEqual(len(self.input_events()), 1)
        self.assertEqual(
            self.counts(), {**self.before, 'improvement_case_exposures': len(exposures)}
        )
        self.assertEqual(self.experiment_generation(), self.generation)

    def test_latest_incomplete_tuning_report_cannot_be_replaced_with_older_supported_report(self):
        self.clear_first_result()
        newer = self.fixture.reports.create(
            self.owner,
            self.lineage.comparison['id'],
            expected_generation=self.generation,
            event_key='compose-input-newest-incomplete',
        )
        with self.assertRaises(DENIED):
            self.build(generation=newer['generation'])
        self.assertEqual(self.input_events(), [])
        self.assertEqual(
            self.counts()['improvement_comparison_reports'],
            self.before['improvement_comparison_reports'] + 1,
        )

    def test_only_current_owner_brain_and_exact_policy_can_build(self):
        outsiders = (self.host_files.other, replace(self.owner, kind='agent', id='model'))
        for principal in outsiders:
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
        self.build_with_late_change(self.clear_first_result)

    def test_late_canonical_source_drift_during_input_blob_write_refuses_publication(self):
        def edit_owner_instructions():
            self.host_files.protected.write_bytes(
                b'Owner instructions changed after input projection.\n'
            )

        self.build_with_late_change(edit_owner_instructions)

    def test_replay_after_real_context_revocation_refuses_and_preserves_encrypted_history(self):
        stored = self.build()
        events = self.input_events()
        counts = self.counts()
        exposures = self.exposure_rows()
        self.plan_fixture.host.revoke(
            self.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='compose-input-revoke-context',
        )
        with self.assertRaises(DENIED):
            self.build()
        self.assertEqual(self.input_events(), events)
        self.assertEqual(json.loads(self.read_blob(stored['input_blob_hash'])), stored['data'])
        self.assertEqual(self.counts(), counts)
        self.assertEqual(self.exposure_rows(), exposures)

    def test_unanchored_engineering_domain_marker_cannot_publish_or_replay_input(self):
        # A deliberately invalid, unanchored marker: not a made-up valid qualification session
        # or native result. The build has to refuse it outright.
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
