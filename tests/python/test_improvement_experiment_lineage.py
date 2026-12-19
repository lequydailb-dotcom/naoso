"""Real frozen B plans tie v2 requests to scoped, immutable SQL and blob history."""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

import improvement_experiment_protocol as P
import improvement_store as IM
import test_improvement_comparison_plans as fixtures
from improvement_trials import TrialStore, _request

if importlib.util.find_spec('improvement_experiment_lineage'):
    from improvement_experiment_lineage import load_lineage
else:
    load_lineage = None

EXPERIMENT = 'association-experiment'
DENIED = (PermissionError, IM.ConflictError)
CASE_SQL = 'SELECT case_json FROM improvement_cases WHERE brain_id=? AND case_set_id=? AND id=?'
SNAPSHOT_SQL = 'SELECT fixture_hash FROM improvement_snapshots WHERE id=? AND brain_id=?'
LINKED_CALL_SQL = (
    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
    'WHERE a.trial_id=?'
)


def first_baseline_position(matrix, cell_count):
    return next(
        position
        for position in range(cell_count)
        if P.matrix_cell(matrix, position)['variant'] == 'baseline'
    )


class LineageTests(unittest.TestCase):
    def setUp(self):
        plan_case = fixtures.ComparisonPlanTests()
        plan_case.setUp()
        self.addCleanup(plan_case.doCleanups)
        self.h = plan_case
        self.owner = plan_case.owner
        self.assets = plan_case.assets
        self.store = plan_case.store
        self.created = plan_case.create()
        self.bound = plan_case.bind()
        self.frozen = plan_case.plans().freeze(
            self.owner,
            EXPERIMENT,
            1,
            'tuning',
            expected_generation=self.bound['generation'],
            event_key='lineage-tuning-matrix',
        )
        with closing(self.store._conn()) as conn:
            comparison_row = conn.execute('SELECT * FROM improvement_comparisons').fetchone()
            definition_row = conn.execute(
                'SELECT definition_json FROM improvement_experiments'
            ).fetchone()
        self.comparison = dict(comparison_row)
        self.value = json.loads(definition_row[0])
        matrix_bytes = self.assets.blobs.read(
            self.owner.brain_id, self.comparison['matrix_blob_hash']
        )
        self.matrix = json.loads(matrix_bytes)
        position = first_baseline_position(self.matrix, self.frozen['cell_count'])
        cell = P.matrix_cell(self.matrix, position)
        lineage = dict(
            version=1,
            context_id=self.value['context_id'],
            definition_hash=self.created['definition_hash'],
            comparison_id=self.comparison['id'],
            comparison_hash=P.comparison_hash(self.comparison),
            matrix_hash=self.comparison['matrix_hash'],
            arm_ordinal=1,
            arm_hash=self.bound['envelope_hash'],
            candidate_id=plan_case.h.candidate['candidate_id'],
            pair_id=cell['pair_id'],
            cell_position=position,
        )
        request = deepcopy(plan_case.h.admitted.request)
        request.pop('qualification_id', None)
        request.update(
            version=2,
            case_id=cell['case_id'],
            variant=cell['variant'],
            repeat=cell['repeat'],
            deadline_at=time.time() + 120,
            lineage=lineage,
        )
        request['pins']['candidate_bundle_hash'] = self.bound['envelope_hash']
        self.request = request

    # --- helpers other suites rely on ------------------------------------------------

    def load(self, request=None, *, current=True, require_link=False, trial_id=None, brain=None):
        self.assertTrue(
            callable(load_lineage), 'Scoped immutable experiment lineage reader is absent'
        )
        chosen = self.request if request is None else request
        with closing(self.store._conn()) as conn:
            return load_lineage(
                conn,
                brain or self.owner.brain_id,
                chosen,
                blobs=self.assets.blobs,
                current=current,
                require_link=require_link,
                trial_id=trial_id,
            )

    def reserve(self, key='reserve-actual-v2-baseline', request=None):
        chosen = self.request if request is None else request
        return TrialStore(self.assets).reserve(self.owner, chosen, event_key=key)

    # --- local helpers -----------------------------------------------------------

    def keep_base(self, event_key):
        self.h.plans().select(
            self.owner,
            EXPERIMENT,
            'keep_base',
            ordinal=None,
            expected_generation=self.frozen['generation'],
            event_key=event_key,
        )

    def revoke_chosen_authority(self, event_key):
        self.h.authoring.records.revoke_authority(
            self.owner, self.bound['authority_id'], expected_generation=1, event_key=event_key
        )

    def begin_cancel(self, event_key):
        self.h.h.records().begin_stop(
            self.owner,
            EXPERIMENT,
            kind='cancelled',
            reason='owner_requested',
            expected_generation=self.frozen['generation'],
            event_key=event_key,
        )

    def trial_and_call_counts(self):
        return self.h.count('improvement_trials'), self.h.count('agent_calls')

    def assert_nothing_reserved_since(self, counts):
        self.assertEqual(self.trial_and_call_counts(), counts)
        self.assertEqual(self.h.count('improvement_experiment_trial_links'), 0)

    def no_decrypt(self, message):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    def live_guard_refuses_when(self, trigger, denied=DENIED):
        """Run live_guard on a new trial; `trigger(digest, matrix_reads)` may act mid-read."""
        trial = self.reserve()
        real_read = self.assets.blobs.read
        matrix_reads = []

        def watched_read(brain, digest):
            content = real_read(brain, digest)
            if digest == self.comparison['matrix_blob_hash']:
                matrix_reads.append(True)
            trigger(digest, len(matrix_reads))
            return content

        with (
            patch.object(self.assets.blobs, 'read', side_effect=watched_read),
            self.assertRaises(denied),
        ):
            self.h.host.live_guard(self.owner, trial['request'])
        return len(matrix_reads)

    def _mutate_during_final_host_matrix_read(self, action):
        done = []

        def on_read(digest, matrix_reads):
            if digest == self.comparison['matrix_blob_hash'] and matrix_reads == 2 and not done:
                done.append(True)
                action()

        self.assertEqual(self.live_guard_refuses_when(on_read), 2)

    def _mutate_during_final_host_fixture_read(self, action):
        with closing(self.store._conn()) as conn:
            lookup = (self.owner.brain_id, self.request['case_set_id'], self.request['case_id'])
            case = json.loads(conn.execute(CASE_SQL, lookup).fetchone()[0])
            snapshot = (case['snapshot_ids'][0], self.owner.brain_id)
            fixture_digest = conn.execute(SNAPSHOT_SQL, snapshot).fetchone()[0]
        done = []

        def on_read(digest, matrix_reads):
            if digest == fixture_digest and matrix_reads == 2 and not done:
                done.append(True)
                action()

        self.live_guard_refuses_when(on_read)
        self.assertTrue(done)

    # --- cases -------------------------------------------------------------------

    def test_an_unlinked_plan_checks_all_immutable_lineage_without_reading_answers(self):
        answer_hashes = {IM._hash(case['answer']) for case in self.h.h.h.f.cases}
        with patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as reads:
            loaded = self.load()
        self.assertEqual(loaded['definition'], self.value)
        expected_cell = P.matrix_cell(self.matrix, self.request['lineage']['cell_position'])
        self.assertEqual(loaded['cell'], expected_cell)
        decrypted = {call.args[1] for call in reads.call_args_list}
        self.assertFalse(answer_hashes & decrypted)
        with self.assertRaises(PermissionError):
            self.load(require_link=True)

    def test_swapping_brain_pair_case_variant_arm_or_comparison_is_refused(self):
        def in_lineage(**values):
            return lambda request: request['lineage'].update(values)

        def at_top(**values):
            return lambda request: request.update(values)

        swaps = (
            in_lineage(pair_id='0' * 64),
            at_top(case_id='case-2'),
            at_top(variant='candidate'),
            in_lineage(candidate_id='other-candidate'),
            in_lineage(comparison_hash='0' * 64),
            in_lineage(context_id='other-context'),
            in_lineage(matrix_hash='0' * 64),
        )
        for swap in swaps:
            altered = deepcopy(self.request)
            swap(altered)
            with self.subTest(mutate=swap), self.assertRaises(DENIED):
                self.load(altered)
        with self.assertRaises(PermissionError):
            self.load(brain=self.h.f.other.brain_id)

    def test_revoking_the_chosen_authority_blocks_current_use_but_not_history(self):
        self.revoke_chosen_authority('revoke-lineage-authority')
        with self.assertRaises(PermissionError):
            self.load()
        self.assertEqual(self.load(current=False)['definition'], self.value)

    def test_the_stop_fence_blocks_current_use_and_history_needs_no_hot_probe(self):
        self.keep_base('stop-before-lineage-dispatch')
        with self.assertRaises(PermissionError):
            self.load()
        no_probe = AssertionError('No native/source probe')
        with patch.object(self.h.host, '_snapshot_observe', side_effect=no_probe):
            self.assertEqual(self.load(current=False)['definition'], self.value)

    def test_a_v2_reservation_links_the_real_trial_and_its_call_in_one_step(self):
        self.assertEqual(_request(self.request), self.request)
        trial = self.reserve()
        with closing(self.store._conn()) as conn:
            link = conn.execute('SELECT * FROM improvement_experiment_trial_links').fetchone()
            call = conn.execute(LINKED_CALL_SQL, (trial['trial_id'],)).fetchone()
        self.assertEqual(link['trial_id'], trial['trial_id'])
        self.assertEqual(link['request_hash'], IM._hash(self.request))
        self.assertIsNone(call['engine_at'])
        self.assertEqual(trial['request']['version'], 2)
        linked = self.load(require_link=True, trial_id=trial['trial_id'])
        self.assertEqual(linked['cell']['variant'], 'baseline')
        self.assertEqual(self.reserve(), trial)
        with self.assertRaises(IM.ConflictError):
            self.load(require_link=True, trial_id=self.h.h.admitted.trial_id)

    def test_a_switched_variant_is_refused_before_any_blob_read_or_call(self):
        flipped = deepcopy(self.request)
        flipped['lineage']['cell_position'] ^= 1
        flipped['variant'] = 'candidate'
        counts = self.trial_and_call_counts()
        with self.no_decrypt('Changed candidate must not decrypt'):
            with self.assertRaisesRegex(PermissionError, 'candidate_execution_unavailable'):
                self.reserve(request=flipped)
            with self.assertRaisesRegex(PermissionError, 'candidate_execution_unavailable'):
                self.h.host.context_loader(self.owner, flipped)
        self.assert_nothing_reserved_since(counts)

    def test_a_failed_reserve_event_rolls_back_trial_call_and_link(self):
        counts = self.trial_and_call_counts()
        real_event = self.assets._event

        def failing_event(conn, principal, key, operation, payload, result):
            if operation == 'trial_reserve':
                raise OSError('Synthetic reservation publication failure')
            return real_event(conn, principal, key, operation, payload, result)

        with patch.object(self.assets, '_event', side_effect=failing_event):
            with self.assertRaises(OSError):
                self.reserve()
        self.assert_nothing_reserved_since(counts)

    def test_stopping_blocks_claims_but_keeps_the_exact_old_link_and_replay(self):
        trial = self.reserve()
        self.keep_base('stop-linked-v2')
        with self.assertRaises(PermissionError):
            TrialStore(self.assets).claim(self.owner, trial['trial_id'], expected_generation=1)
        history = self.load(current=False, require_link=True, trial_id=trial['trial_id'])
        self.assertEqual(history['cell']['variant'], 'baseline')
        self.assertEqual(self.reserve(), trial)

    def test_host_callbacks_need_a_real_link_before_any_context_loads(self):
        host = self.h.host
        with self.assertRaises(PermissionError):
            host.context_loader(self.owner, self.request)
        with self.assertRaises(PermissionError):
            host.live_guard(self.owner, self.request)
        trial = self.reserve()
        context = host.context_loader(self.owner, trial['request'])
        self.assertEqual(IM._hash(context), self.value['baseline_context_hash'])
        guard = host.live_guard(self.owner, trial['request'])
        self.assertEqual(guard['grant_hash'], self.value['grant_hash'])

    def test_the_host_checks_stop_again_after_a_slow_source_observation(self):
        trial = self.reserve()
        real_observe = self.h.host._observe
        stopped = []

        def observe_then_stop(*args):
            observation = real_observe(*args)
            if not stopped:
                stopped.append(True)
                self.keep_base('host-guard-stop-race')
            return observation

        with (
            patch.object(self.h.host, '_observe', side_effect=observe_then_stop),
            self.assertRaises(PermissionError),
        ):
            self.h.host.live_guard(self.owner, trial['request'])

    def test_a_v1_downgrade_cannot_dodge_experiment_ownership_or_the_stop(self):
        downgraded = deepcopy(self.request)
        downgraded.update(version=1)
        downgraded.pop('lineage')
        pins = downgraded['pins']
        pins['candidate_bundle_hash'] = pins['base_bundle_hash']
        counts = self.trial_and_call_counts()
        for phase in ('probing', 'stopping'):
            if phase == 'stopping':
                self.keep_base('stop-before-downgrade')
            with self.subTest(phase=phase), self.no_decrypt('Downgrade cannot decrypt'):
                with self.assertRaisesRegex(PermissionError, 'version_required'):
                    self.reserve(key='downgraded-' + phase, request=downgraded)
                with self.assertRaisesRegex(PermissionError, 'version_required'):
                    self.h.host.context_loader(self.owner, downgraded)
        self.assert_nothing_reserved_since(counts)
        with self.no_decrypt('Legacy history remains cold'):
            self.assertEqual(self.h.h.h.admit(), self.h.h.admitted)

    def test_the_last_matrix_read_rechecks_the_grant_after_a_real_revoke(self):
        self._mutate_during_final_host_matrix_read(
            lambda: self.revoke_chosen_authority('revoke-during-final-matrix-read')
        )

    def test_the_last_matrix_read_rechecks_the_stop_fence_with_no_selection_row(self):
        self._mutate_during_final_host_matrix_read(
            lambda: self.begin_cancel('stop-during-final-matrix-read')
        )

    def test_the_last_fixture_read_rechecks_the_grant_after_a_revoke(self):
        self._mutate_during_final_host_fixture_read(
            lambda: self.revoke_chosen_authority('revoke-during-final-fixture-read')
        )

    def test_the_last_fixture_read_rechecks_the_stop_fence_with_no_selection(self):
        self._mutate_during_final_host_fixture_read(
            lambda: self.begin_cancel('stop-during-final-fixture-read')
        )

    def test_the_last_fixture_read_observes_the_protected_source_again_after_a_late_edit(self):
        self._mutate_during_final_host_fixture_read(
            lambda: self.h.f.protected.write_bytes(
                b'Changed protected source during final fixture decryption.\n'
            )
        )

    def test_the_observer_rechecks_the_protected_capture_after_reading_the_target(self):
        done = []

        def on_read(digest, matrix_reads):
            if digest == self.value['base_hash'] and matrix_reads == 2 and not done:
                done.append(True)
                self.h.f.protected.write_bytes(
                    b'Changed protected source during observer target decryption.\n'
                )

        self.live_guard_refuses_when(on_read, denied=IM.ConflictError)
        self.assertTrue(done)

    def test_a_second_challenger_gets_its_own_fresh_baseline_for_the_same_case(self):
        first = self.reserve()
        plans = self.h.plans()
        original_candidate = self.h.h.candidate
        proposal = json.loads(
            self.assets.blobs.read(self.owner.brain_id, original_candidate['patch_hash'])
        )
        proposal['replacement'] = 'Retain owner rules.\nCheck unmatched rows before totals.\n'
        challenger = self.h.authoring.stage(
            self.owner, EXPERIMENT, proposal, event_key='v2-other-challenger'
        )
        arm = plans.bind_arm(
            self.owner,
            EXPERIMENT,
            challenger['candidate_id'],
            challenger['edit_authority']['authority_id'],
            expected_generation=self.frozen['generation'],
            event_key='v2-bind-other-challenger',
        )
        frozen = plans.freeze(
            self.owner,
            EXPERIMENT,
            2,
            'tuning',
            expected_generation=arm['generation'],
            event_key='v2-freeze-other-challenger',
        )
        with closing(self.store._conn()) as conn:
            comparison = dict(
                conn.execute(
                    'SELECT * FROM improvement_comparisons WHERE id=?', (frozen['comparison_id'],)
                ).fetchone()
            )
        matrix = json.loads(
            self.assets.blobs.read(self.owner.brain_id, comparison['matrix_blob_hash'])
        )
        position = first_baseline_position(matrix, frozen['cell_count'])
        request = deepcopy(self.request)
        request['pins']['candidate_bundle_hash'] = arm['envelope_hash']
        request['lineage'].update(
            comparison_id=comparison['id'],
            comparison_hash=P.comparison_hash(comparison),
            matrix_hash=comparison['matrix_hash'],
            arm_ordinal=2,
            arm_hash=arm['envelope_hash'],
            candidate_id=challenger['candidate_id'],
            pair_id=P.matrix_cell(matrix, position)['pair_id'],
            cell_position=position,
        )
        second = self.reserve(key='reserve-actual-second-baseline', request=request)
        self.assertNotEqual(first['trial_id'], second['trial_id'])

        def cell_identity(value):
            return value['case_id'], value['repeat'], value['variant']

        self.assertEqual(cell_identity(request), cell_identity(self.request))
        self.assertEqual(self.h.count('improvement_experiment_trial_links'), 2)
        self.assertNotEqual(first['attempts'][0]['call_id'], second['attempts'][0]['call_id'])


if __name__ == '__main__':
    unittest.main()
