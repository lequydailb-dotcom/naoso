"""Experiment plans the host derives itself, from the real encrypted context and real proposals.

Several suites build a `ComparisonPlanTests` and read its attributes (`h`, `f`, `owner`, `assets`,
`store`, `host`, `authoring`) or call `plans`, `request`, `create`, `count` and `bind`, so those
keep their names and signatures.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import json
import stat
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_cases as IC
import improvement_assets as IA
import improvement_store as IM
import test_improvement_experiments as fixtures
from improvement_skill_candidates import SkillCandidates

ExperimentPlans = None
if importlib.util.find_spec('improvement_comparison_plans'):
    from improvement_comparison_plans import ExperimentPlans

EXPERIMENT = 'association-experiment'
OTHER_EXPERIMENT = 'another-authoring-experiment'
REGION_START = b'Retain owner rules.'
# Fields the owner is not allowed to choose; the host derives each one itself.
OWNER_SUPPLIED_EXTRAS = (
    {'grant_hash': '0' * 64},
    {'repeat_policy': {'kind': 'pilot', 'repeats': 1}},
    {'timeout_seconds': True},
    {'expected_context_generation': True},
)
NAMED_IDS = (
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'base_bundle_id',
    'contract_id',
    'case_set_id',
)


class ComparisonPlanTests(unittest.TestCase):
    def setUp(self):
        self.h = fixtures.ExperimentTests()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.f = self.h.f
        self.owner = self.h.owner
        self.assets = self.h.assets
        self.store = self.h.store
        self.host = self.h.h.host
        self.authoring = SkillCandidates(self.assets, pack_state_dir=self.f.root / 'packs')

    # Helpers other suites call

    def plans(self):
        self.assertIsNotNone(ExperimentPlans, 'improvement_comparison_plans is missing')
        return ExperimentPlans(self.host, self.authoring)

    def request(self, **changes):
        public = self.h.h.public
        body = {
            'experiment_id': public['experiment_id'],
            'contract_id': public['contract_id'],
            'case_set_id': public['case_set_id'],
            'base_bundle_id': public['base_bundle_id'],
            'expected_context_generation': 1,
            'repeat_policy': 'feasibility',
            'timeout_seconds': 120,
        }
        body.update(changes)
        return body

    def create(self, key='create-host-experiment', **changes):
        return self.plans().create(self.owner, self.request(**changes), event_key=key)

    def count(self, table):
        with closing(self.store._conn()) as db:
            return db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]

    def bind(self, *, key='bind-real-arm', **changes):
        candidate = self.h.candidate
        return self.plans().bind_arm(
            self.owner,
            EXPERIMENT,
            candidate['candidate_id'],
            candidate['edit_authority']['authority_id'],
            expected_generation=1,
            event_key=key,
            **changes,
        )

    # Helpers for this file only

    def freeze(self, ordinal, kind, generation, key):
        return self.plans().freeze(
            self.owner, EXPERIMENT, ordinal, kind, expected_generation=generation, event_key=key
        )

    def select(self, choice, generation, key, ordinal=None):
        return self.plans().select(
            self.owner,
            EXPERIMENT,
            choice,
            ordinal=ordinal,
            expected_generation=generation,
            event_key=key,
        )

    def revoke_context(self, key):
        self.host.revoke(self.owner, EXPERIMENT, expected_generation=1, event_key=key)

    def stored_proposal(self):
        """The encrypted patch behind the fixture candidate, decoded."""
        return json.loads(
            self.assets.blobs.read(self.owner.brain_id, self.h.candidate['patch_hash'])
        )

    def authorize_fresh_diff(self, key):
        candidate = self.h.candidate
        return self.authoring.authorize_diff(
            self.owner,
            candidate['candidate_id'],
            expected_generation=1,
            before_hash=candidate['base_hash'],
            after_hash=candidate['content_hash'],
            event_key=key,
        )

    def phase_record(self):
        return self.h.records().get(self.owner, EXPERIMENT)

    # Creating the plan

    def test_create_derives_the_definition_without_trials_or_answer_reads(self):
        counts_before = (self.count('improvement_trials'), self.count('agent_calls'))
        answer_hashes = {IM._hash(case['answer']) for case in self.h.h.f.cases}
        with patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as reads:
            result = self.create()
        self.assertEqual(result['phase'], 'proposed')
        with closing(self.store._conn()) as db:
            stored = db.execute('SELECT definition_json FROM improvement_experiments').fetchone()
        expected = self.h.definition()
        expected['decision_policy']['multiple_tests'] = 2
        self.assertEqual(json.loads(stored[0]), expected)
        blobs_read = {call.args[1] for call in reads.call_args_list}
        self.assertFalse(answer_hashes & blobs_read)
        self.assertEqual(
            (self.count('improvement_trials'), self.count('agent_calls')), counts_before
        )
        self.assertNotIn(str(self.f.root), json.dumps(result))

    def test_create_replay_after_revoke_neither_observes_nor_regrants(self):
        result = self.create()
        self.revoke_context('revoke-planned-context')
        with (
            patch.object(
                self.host, '_snapshot_observe', side_effect=AssertionError('Replay cannot observe')
            ),
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
            ),
        ):
            self.assertEqual(self.create(), result)
        with self.assertRaises(PermissionError):
            self.create(key='new-event-after-revocation')

    def test_a_case_set_not_linked_to_the_experiment_is_refused(self):
        stripped = [{**case, 'evaluator_refs': []} for case in self.h.h.f.cases]
        loose = IC.CaseStore(self.assets).put_case_set(
            self.owner, stripped, 543, event_key='unassociated-experiment-cases'
        )
        with self.assertRaisesRegex(PermissionError, 'unassociated'):
            self.create(case_set_id=loose['case_set_id'])
        self.assertEqual(self.count('improvement_experiments'), 0)

    def test_a_source_edit_mid_observation_leaves_no_plan_or_event(self):
        real_observe = self.host._snapshot_observe
        observed = []

        def edit_after_first(principal, binding):
            real_observe(principal, binding)
            observed.append(True)
            if len(observed) == 1:
                self.f.skill.write_bytes(
                    self.f.skill.read_bytes() + b'\nUnreviewed external change.\n'
                )

        with patch.object(self.host, '_snapshot_observe', side_effect=edit_after_first):
            with self.assertRaises((PermissionError, IM.ConflictError)):
                self.create()
        self.assertEqual(self.count('improvement_experiments'), 0)
        event_lookup = "SELECT 1 FROM improvement_events WHERE event_key='create-host-experiment'"
        with closing(self.store._conn()) as db:
            self.assertIsNone(db.execute(event_lookup).fetchone())

    def test_owner_input_cannot_set_pins_or_repeats(self):
        for extra in OWNER_SUPPLIED_EXTRAS:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.create(**extra)

    # Binding arms

    def test_bind_checks_the_real_proposal_and_pins_its_authority(self):
        self.create()
        bound = self.bind()
        candidate = self.h.candidate
        self.assertEqual(bound['ordinal'], 1)
        self.assertEqual(bound['candidate_id'], candidate['candidate_id'])
        with closing(self.store._conn()) as db:
            arm = db.execute('SELECT * FROM improvement_experiment_arms').fetchone()
            envelope = json.loads(arm['envelope_json'])
        self.assertEqual(arm['envelope_hash'], IM._hash(envelope))
        self.assertEqual(envelope['authority_id'], candidate['edit_authority']['authority_id'])
        self.assertEqual(envelope['content_hash'], candidate['content_hash'])
        self.assertEqual(envelope['semantic_status'], 'unreviewed')
        self.assertNotIn('after', envelope)

    def test_a_revoked_region_cannot_bind_but_a_new_exact_diff_can(self):
        self.create()
        candidate = self.h.candidate
        self.authoring.records.revoke_authority(
            self.owner,
            candidate['edit_authority']['authority_id'],
            expected_generation=1,
            event_key='revoke-arm-region',
        )
        with self.assertRaisesRegex(PermissionError, 'authority'):
            self.bind()
        exact = self.authorize_fresh_diff('fresh-arm-exact-diff')
        bound = self.plans().bind_arm(
            self.owner,
            EXPERIMENT,
            candidate['candidate_id'],
            exact['authority_id'],
            expected_generation=1,
            event_key='bind-explicit-diff',
        )
        self.assertEqual(bound['authority_id'], exact['authority_id'])
        record = self.authoring.records.get(self.owner, candidate['candidate_id'])
        self.assertEqual(record['semantic_status'], 'unreviewed')

    def test_a_pinned_arm_does_not_slide_onto_a_newer_diff(self):
        self.create()
        bound = self.bind()
        self.authoring.records.revoke_authority(
            self.owner, bound['authority_id'], expected_generation=1, event_key='revoke-pinned-arm'
        )
        self.authorize_fresh_diff('other-active-diff')
        with self.assertRaisesRegex(PermissionError, 'authority'):
            self.freeze(1, 'tuning', bound['generation'], 'no-silent-authority-switch')
        self.assertEqual(self.count('improvement_comparisons'), 0)
        with patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot regrant')
        ):
            self.assertEqual(self.bind(), bound)

    def test_a_proposal_from_another_context_cannot_be_moved_in(self):
        self.create()
        raw = self.f.skill.read_bytes()
        self.host.create(
            self.owner,
            OTHER_EXPERIMENT,
            self.f.surface,
            [self.f.target['target_id']],
            source_refs=self.h.h.f.refs,
            event_key='another-authoring-context',
        )
        region = self.authoring.declare_region(
            self.owner,
            OTHER_EXPERIMENT,
            self.f.target['revision_id'],
            raw.index(REGION_START),
            len(raw),
            expected_target_generation=1,
            event_key='another-authoring-region',
        )
        elsewhere = self.authoring.stage(
            self.owner,
            OTHER_EXPERIMENT,
            self.stored_proposal(),
            event_key='another-authoring-stage',
        )
        with self.assertRaisesRegex(PermissionError, 'scope'):
            self.plans().bind_arm(
                self.owner,
                EXPERIMENT,
                elsewhere['candidate_id'],
                region['authority_id'],
                expected_generation=1,
                event_key='transplant-another-context',
            )
        self.assertEqual(self.count('improvement_experiment_arms'), 0)

    def test_a_corrupt_encrypted_proposal_is_not_bound(self):
        from improvement_blobs import AssetUnavailable

        self.create()
        provenance = self.h.candidate['provenance_hash']
        self.assets.blobs._path(self.owner.brain_id, provenance).write_text(
            'enc:broken', encoding='ascii'
        )
        with self.assertRaises(AssetUnavailable):
            self.bind()
        self.assertEqual(self.count('improvement_experiment_arms'), 0)

    # Freezing comparisons

    def test_tuning_freeze_builds_the_matrix_without_reserving_anything(self):
        self.create()
        bound = self.bind()
        counts_before = (self.count('agent_calls'), self.count('improvement_qualification_claims'))
        result = self.freeze(1, 'tuning', bound['generation'], 'freeze-tuning-arm')
        self.assertEqual(result['cell_count'], 2)
        with closing(self.store._conn()) as db:
            comparison = db.execute('SELECT * FROM improvement_comparisons').fetchone()
        matrix_blob = self.assets.blobs.read(self.owner.brain_id, comparison['matrix_blob_hash'])
        matrix = json.loads(matrix_blob)
        tuning_ids = [case['id'] for case in self.h.h.f.cases if case['split'] == 'tuning']
        self.assertEqual([pair['case_id'] for pair in matrix['pairs']], tuning_ids)
        self.assertEqual({pair['repeat'] for pair in matrix['pairs']}, {1})
        self.assertEqual(IM._hash(matrix), comparison['matrix_hash'])
        self.assertNotIn('private-owner-answer', json.dumps(matrix) + json.dumps(result))
        counts_after = (self.count('agent_calls'), self.count('improvement_qualification_claims'))
        self.assertEqual(counts_after, counts_before)
        with self.assertRaises(IM.ConflictError):
            self.freeze(1, 'tuning', result['generation'], 'second-freeze-same-arm')

    def test_each_arm_gets_its_own_baseline_comparison(self):
        self.create()
        first = self.bind()
        variant = self.stored_proposal()
        variant['replacement'] = 'Retain owner rules.\nReconcile unmatched rows first.\n'
        second = self.authoring.stage(
            self.owner, EXPERIMENT, variant, event_key='second-real-proposal'
        )
        bound = self.plans().bind_arm(
            self.owner,
            EXPERIMENT,
            second['candidate_id'],
            second['edit_authority']['authority_id'],
            expected_generation=first['generation'],
            event_key='bind-second-arm',
        )
        self.assertEqual(bound['ordinal'], 2)
        one = self.freeze(1, 'tuning', bound['generation'], 'first-arm-fresh-baseline')
        two = self.freeze(2, 'tuning', one['generation'], 'second-arm-fresh-baseline')
        self.assertNotEqual(one['comparison_id'], two['comparison_id'])
        self.assertNotEqual(one['matrix_hash'], two['matrix_hash'])
        first_pair_ids = []
        with closing(self.store._conn()) as db:
            for (blob_hash,) in db.execute('SELECT matrix_blob_hash FROM improvement_comparisons'):
                matrix = json.loads(self.assets.blobs.read(self.owner.brain_id, blob_hash))
                first_pair_ids.append(matrix['pairs'][0]['pair_id'])
        self.assertEqual(len(set(first_pair_ids)), 2)

    def test_a_permission_change_while_publishing_the_matrix_rolls_back(self):
        self.create()
        bound = self.bind()
        mode = self.f.skill.stat().st_mode
        real_write = self.assets.blobs.write

        def write_then_lock(*args):
            written = real_write(*args)
            self.f.skill.chmod(mode & ~stat.S_IWUSR)
            return written

        try:
            with patch.object(self.assets.blobs, 'write', side_effect=write_then_lock):
                with self.assertRaises((PermissionError, IM.ConflictError, IA.SourceError)):
                    self.freeze(1, 'tuning', bound['generation'], 'matrix-source-race')
        finally:
            self.f.skill.chmod(mode)
        self.assertEqual(self.count('improvement_comparisons'), 0)
        self.assertEqual(self.phase_record()['generation'], bound['generation'])

    def test_a_frozen_matrix_and_stop_replay_without_hot_reads(self):
        self.create()
        bound = self.bind()
        frozen = self.freeze(1, 'tuning', bound['generation'], 'historical-freeze')
        stopped = self.select('keep_base', frozen['generation'], 'historical-keep-base')
        with (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
            ),
            patch.object(
                self.host, '_snapshot_observe', side_effect=AssertionError('Replay cannot observe')
            ),
        ):
            self.assertEqual(
                self.freeze(1, 'tuning', bound['generation'], 'historical-freeze'), frozen
            )
            self.assertEqual(
                self.select('keep_base', frozen['generation'], 'historical-keep-base'), stopped
            )

    # Selecting and sealing

    def test_keep_base_seals_and_stops_even_after_the_context_is_revoked(self):
        created = self.create()
        claims_before = self.count('improvement_qualification_claims')
        self.revoke_context('revoke-before-keep')
        no_sources = AssertionError('Stop cannot need sources')
        with patch.object(self.host, '_snapshot_observe', side_effect=no_sources):
            result = self.select('keep_base', created['generation'], 'keep-current-baseline')
        self.assertEqual((result['phase'], result['stop_kind']), ('stopping', 'completed'))
        with closing(self.store._conn()) as db:
            selection = db.execute('SELECT * FROM improvement_experiment_selections').fetchone()
            self.assertEqual(selection['choice'], 'keep_base')
            self.assertEqual(selection['event_key'], 'keep-current-baseline')
        self.assertEqual(self.count('improvement_qualification_claims'), claims_before)

    def test_choosing_a_candidate_or_final_freeze_needs_a_verified_report(self):
        self.create()
        bound = self.bind()
        with self.assertRaisesRegex(PermissionError, 'report_unavailable'):
            self.select(
                'candidate', bound['generation'], 'unreviewed-candidate-selection', ordinal=1
            )
        with self.assertRaises(PermissionError):
            self.freeze(1, 'final', bound['generation'], 'unselected-final-comparison')
        self.assertEqual(self.count('improvement_experiment_selections'), 0)

    def test_a_sealed_experiment_takes_no_edits_yet_keeps_replay_review_and_revoke(self):
        from improvement_private_review import PrivateReview

        created = self.create()
        candidate = self.h.candidate
        self.select('keep_base', created['generation'], 'seal-before-extra-edits')
        proposal = self.stored_proposal()
        with self.assertRaisesRegex(IM.ConflictError, 'sealed'):
            self.authoring.stage(self.owner, EXPERIMENT, proposal, event_key='stage-after-seal')
        raw = self.f.skill.read_bytes()
        with self.assertRaisesRegex(IM.ConflictError, 'sealed'):
            self.authoring.declare_region(
                self.owner,
                EXPERIMENT,
                candidate['base_revision_id'],
                raw.index(REGION_START),
                len(raw),
                expected_target_generation=1,
                event_key='region-after-seal',
            )
        with self.assertRaisesRegex(IM.ConflictError, 'sealed'):
            self.authorize_fresh_diff('diff-after-seal')
        # The original staging event still replays to the same candidate.
        replayed = self.authoring.stage(
            self.owner, EXPERIMENT, proposal, event_key='legacy-a-stage'
        )
        self.assertEqual(replayed, candidate)
        review = PrivateReview(self.assets, pack_state_dir=self.f.root / 'packs')
        self.assertTrue(review.candidate(self.owner, candidate['candidate_id']))
        revoked = self.authoring.records.revoke_authority(
            self.owner,
            candidate['edit_authority']['authority_id'],
            expected_generation=1,
            event_key='revoke-after-seal',
        )
        self.assertEqual(revoked['status'], 'revoked')

    def test_keep_base_landing_mid_staging_blocks_the_late_writer(self):
        created = self.create()
        proposal = self.stored_proposal()
        real_observe = self.authoring.observe
        stopped_once = []

        def stop_while_reading(*args):
            observed = real_observe(*args)
            if not stopped_once:
                stopped_once.append(True)
                self.select('keep_base', created['generation'], 'stop-during-staging')
            return observed

        with patch.object(self.authoring, 'observe', side_effect=stop_while_reading):
            with self.assertRaisesRegex(IM.ConflictError, 'sealed'):
                self.authoring.stage(
                    self.owner, EXPERIMENT, proposal, event_key='staging-late-writer'
                )
        self.assertEqual(self.count('improvement_skill_candidates'), 1)
        self.assertEqual(self.phase_record()['phase'], 'stopping')

    def test_keep_base_racing_a_freeze_leaves_one_winner(self):
        self.create()
        bound = self.bind()
        generation = bound['generation']
        both_ready = threading.Barrier(2)

        def act(worker):
            both_ready.wait()
            try:
                if worker == 0:
                    return self.select('keep_base', generation, 'concurrent-keep-base')
                return self.freeze(1, 'tuning', generation, 'concurrent-freeze')
            except IM.ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(act, (0, 1)))
        self.assertEqual(sum(outcome is not None for outcome in outcomes), 1)
        written = self.count('improvement_experiment_selections') + self.count(
            'improvement_comparisons'
        )
        self.assertEqual(written, 1)

    def test_a_failed_select_event_undoes_the_seal_and_stop(self):
        created = self.create()
        real_event = self.assets._event

        def fail_on_select(connection, principal, key, operation, payload, result):
            if operation == 'experiment_select':
                raise OSError('Synthetic event persistence failure')
            return real_event(connection, principal, key, operation, payload, result)

        with patch.object(self.assets, '_event', side_effect=fail_on_select):
            with self.assertRaises(OSError):
                self.select('keep_base', created['generation'], 'atomic-keep-base-failure')
        self.assertEqual(self.count('improvement_experiment_selections'), 0)
        self.assertEqual(self.phase_record(), created)

    # Protected context changing during the last reads

    def test_protected_rules_changed_during_final_create_reads_block_commit(self):
        real_observe = self.host._snapshot_observe
        real_read = self.assets.blobs.read
        observations = []
        edited = []

        def count_observation(*args):
            real_observe(*args)
            observations.append(True)

        def edit_after_second_observation(*args):
            data = real_read(*args)
            if len(observations) >= 2 and not edited:
                edited.append(True)
                self.f.protected.write_bytes(
                    b'Changed protected owner instructions during final encrypted reads.\n'
                )
            return data

        with (
            patch.object(self.host, '_snapshot_observe', side_effect=count_observation),
            patch.object(self.assets.blobs, 'read', side_effect=edit_after_second_observation),
        ):
            with self.assertRaises(IM.ConflictError):
                self.create()
        self.assertTrue(edited)
        self.assertEqual(self.count('improvement_experiments'), 0)

    def test_protected_rules_changed_during_final_proposal_read_block_bind(self):
        self.create()
        real_read = self.authoring.read_proposal
        reads = []

        def edit_on_third_read(*args):
            proposal = real_read(*args)
            reads.append(True)
            if len(reads) == 3:
                self.f.protected.write_bytes(
                    b'Changed protected owner instructions during final proposal read.\n'
                )
            return proposal

        with patch.object(self.authoring, 'read_proposal', side_effect=edit_on_third_read):
            # The plans object must wrap this very authoring instance so the hook is seen.
            plans = self.plans()
            candidate = self.h.candidate
            with self.assertRaises(IM.ConflictError):
                plans.bind_arm(
                    self.owner,
                    EXPERIMENT,
                    candidate['candidate_id'],
                    candidate['edit_authority']['authority_id'],
                    expected_generation=1,
                    event_key='protected-context-bind-race',
                )
        self.assertEqual(self.count('improvement_experiment_arms'), 0)


class MatrixTests(unittest.TestCase):
    def definition(self):
        """A closed, pure definition: no store, runtime or independence claim behind it."""
        from improvement_experiment_protocol import _DEFINITION

        definition = dict.fromkeys(_DEFINITION, 'a' * 64)
        definition.update({name: name for name in NAMED_IDS})
        definition.update(
            version=1,
            base_generation=1,
            context_generation=1,
            policy_version=1,
            repeat_policy={'kind': 'pilot', 'repeats': 2},
            timeout_seconds=120,
            evidence_class='technical',
            endpoint={'kind': 'binary_all_pass', 'criterion_id': 'content', 'direction': 'higher'},
            decision_policy={'id': 'paired-skill-v1', 'version': 1, 'multiple_tests': 2},
            evaluator={'id': 'synthetic', 'version': '1', 'hash': 'b' * 64},
        )
        return definition

    def test_the_largest_matrix_is_complete_balanced_stable_and_small_enough(self):
        from improvement_experiment_protocol import comparison_matrix

        definition = self.definition()
        cases = [f'case{index:04d}' + 'x' * 120 for index in range(1000)]

        def build(arm_hash='c' * 64, case_ids=cases, seed=99):
            return comparison_matrix(definition, arm_hash, 2, 'final', case_ids, seed)

        matrix = build()
        pairs = matrix['pairs']
        self.assertEqual(len(pairs), 2000)
        self.assertEqual(len({pair['pair_id'] for pair in pairs}), 2000)
        every_cell = {(case, repeat) for case in cases for repeat in (1, 2)}
        self.assertEqual({(pair['case_id'], pair['repeat']) for pair in pairs}, every_cell)
        self.assertEqual(sum(pair['first_variant'] == 'baseline' for pair in pairs), 1000)
        # Neighbouring pairs always start from opposite variants.
        for left, right in zip(pairs[0::2], pairs[1::2]):
            self.assertNotEqual(left['first_variant'], right['first_variant'])
        self.assertLessEqual(len(IM._json(matrix).encode('utf-8')), 1048576)
        self.assertEqual(build(case_ids=list(reversed(cases))), matrix)
        self.assertNotEqual(build(seed=100), matrix)
        self.assertNotEqual(build(arm_hash='d' * 64), matrix)

    def test_repeated_cases_unknown_kinds_and_a_third_arm_are_refused(self):
        from improvement_experiment_protocol import comparison_matrix

        for args in (
            ('c' * 64, 1, 'tuning', ['same', 'same'], 0),
            ('c' * 64, 3, 'tuning', ['case'], 0),
            ('c' * 64, 1, 'other', ['case'], 0),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                comparison_matrix(self.definition(), *args)


if __name__ == '__main__':
    unittest.main()
