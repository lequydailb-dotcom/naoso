"""Effective views come from the real current sources and are published all at once.

`SourceFixture` is shared by many view, native and recipe tests: they borrow its
methods by name (`views_service`, `generation`, `freeze`, `counts` and the scope
setup), so those names and signatures stay as they are. `ProbeObservationPolicyTests`
is also built directly by the native downstream test for its `evidence`.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import copy
import asyncio
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_experiment_protocol import comparison_hash
import test_improvement_view_schema as fixtures

PUBLICATION_TABLES = (
    'improvement_effective_views',
    'improvement_effective_view_assets',
    'improvement_comparison_views',
    'agent_calls',
)

# Native check ids in the order the shipped evidence lists them; the last one matters
# because some cases drop or replace the final record.
NATIVE_CHECK_IDS = (
    'materialization',
    'worker_protocol',
    'installation',
    'tool_inventory',
    'side_effects',
    'completion',
    'actual_model',
    'actual_reasoning',
    'native_session',
    'actual_input_use',
)

# The two checks that are only observed, never proven, with the reason each must carry.
OBSERVATION_ONLY_REASONS = {
    'actual_reasoning': 'native_reasoning_unobserved',
    'actual_input_use': 'semantic_input_use_unobserved',
}

OBSERVED_UNKNOWNS = ('actual_input_use', 'actual_reasoning')


class SourceFixture:
    setUp = fixtures.ViewScopeTests.setUp
    factory = fixtures.ViewScopeTests.factory
    prepare = fixtures.ViewScopeTests.prepare
    adapter = fixtures.ViewScopeTests.adapter
    body_patch = fixtures.ViewScopeTests.body_patch
    service = fixtures.ViewScopeTests.service
    review = fixtures.ViewScopeTests.review
    asyncSetUp = fixtures.ViewScopeTests.asyncSetUp

    def views_service(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_views'),
            'Concrete current-source view publisher is absent',
        )
        views_module = importlib.import_module('improvement_views')
        return views_module.EffectiveViews(self.f.plans, self.semantic_subject)

    def generation(self):
        """Current generation of the experiment behind the fixture comparison."""
        with closing(self.assets.store._conn()) as connection:
            row = connection.execute(
                'SELECT generation FROM improvement_experiments WHERE id=? AND brain_id=?',
                (self.comparison['experiment_id'], self.owner.brain_id),
            ).fetchone()
        return row[0]

    def freeze(self, subject, *, generation=None, key='owner-freeze-actual-views'):
        if generation is None:
            generation = self.generation()
        return subject.freeze_comparison(
            self.owner,
            self.comparison['id'],
            expected_generation=generation,
            event_key=key,
        )

    def counts(self):
        """Row counts of the publication tables, agent calls last."""
        with closing(self.assets.store._conn()) as connection:
            totals = [
                connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in PUBLICATION_TABLES
            ]
        return tuple(totals)


class EffectiveViewSourceTests(SourceFixture, unittest.IsolatedAsyncioTestCase):
    def edit_skill(self, note):
        skill_file = self.f.f.f.skill
        skill_file.write_bytes(skill_file.read_bytes() + note)

    def refuse_reads(self, reason):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(reason))

    def assert_nothing_published(self, view_service, counts_before, generation_before):
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.generation(), generation_before)
        self.assertIsNone(view_service.read_existing(self.owner, self.comparison['id']))

    async def test_freeze_publishes_the_pair_and_serves_the_exact_authorized_bytes(self):
        view_service = self.views_service()
        skill_before = self.f.f.f.skill.read_bytes()
        counts_before = self.counts()
        generation_before = self.generation()
        frozen = self.freeze(view_service)
        self.assertEqual(self.counts(), (2, 2, 1, counts_before[-1]))
        self.assertEqual(frozen['generation'], generation_before + 1)
        self.assertEqual(self.generation(), generation_before + 1)
        comparison_id = self.comparison['id']
        baseline = view_service.load_current(self.owner, comparison_id, 'baseline')
        candidate = view_service.load_current(self.owner, comparison_id, 'candidate')
        proposal_bytes = self.assets.blobs.read(self.owner.brain_id, self.proposal['content_hash'])
        self.assertEqual(baseline.content, skill_before)
        self.assertEqual(candidate.content, proposal_bytes)
        self.assertNotEqual(baseline.content, candidate.content)
        self.assertEqual(baseline.manifest['target'], candidate.manifest['target'])
        self.assertEqual(baseline.manifest['comparison_hash'], comparison_hash(self.comparison))
        self.assertEqual(baseline.manifest['semantic'], candidate.manifest['semantic'])
        # Freezing reads the sources but never rewrites them or reviews the proposal.
        self.assertEqual(self.f.f.f.skill.read_bytes(), skill_before)
        evidence = self.semantic_subject.current_evidence(self.owner, self.proposal['id'])
        self.assertEqual(evidence['verdict'], 'unknown')
        record = self.f.plans.authoring.records.get(self.owner, self.proposal['id'])
        self.assertEqual(record['semantic_status'], 'unreviewed')

    async def test_source_edit_while_writing_encrypted_blobs_publishes_nothing(self):
        view_service = self.views_service()
        counts_before = self.counts()
        generation_before = self.generation()
        original_write = self.assets.blobs.write
        edited = False

        def write_then_edit_once(brain, raw):
            nonlocal edited
            digest = original_write(brain, raw)
            payload = json.loads(raw)
            is_baseline_technical = (
                payload.get('evidence_class') == 'technical'
                and payload.get('variant') == 'baseline'
            )
            if is_baseline_technical and not edited:
                edited = True
                self.edit_skill(b'\nUnreviewed source change.\n')
            return digest

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_edit_once),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.freeze(view_service, generation=generation_before)
        self.assertTrue(edited)
        self.assert_nothing_published(view_service, counts_before, generation_before)

    async def test_failed_candidate_insert_rolls_back_the_whole_freeze(self):
        view_service = self.views_service()
        counts_before = self.counts()
        generation_before = self.generation()
        original_insert = view_service._insert_view

        def fail_on_candidate(connection, row, asset):
            if row['variant'] == 'candidate':
                raise sqlite3.OperationalError('actual second view publication failed')
            return original_insert(connection, row, asset)

        with (
            patch.object(view_service, '_insert_view', side_effect=fail_on_candidate),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.freeze(view_service, generation=generation_before)
        self.assertEqual(self.counts(), counts_before)
        self.assertEqual(self.generation(), generation_before)
        with closing(self.assets.store._conn()) as connection:
            freeze_events = connection.execute(
                "SELECT count(*) FROM improvement_events WHERE operation='comparison_views_freeze'"
            ).fetchone()[0]
        self.assertEqual(freeze_events, 0)
        # The same generation can still be frozen once the failure is gone.
        self.freeze(view_service, generation=generation_before)
        self.assertEqual(self.counts()[:3], (2, 2, 1))

    async def test_replay_and_cold_metadata_outlive_policy_off_and_revocation(self):
        view_service = self.views_service()
        generation_before = self.generation()
        frozen = self.freeze(view_service, generation=generation_before)
        metadata = view_service.read_existing(self.owner, self.comparison['id'])
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='views-policy-off-after-publication'
        )
        self.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='views-revoke-after-publication',
        )
        no_observation = patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('Cold replay cannot observe'),
        )
        with self.refuse_reads('Cold replay cannot decrypt'), no_observation:
            self.assertEqual(self.freeze(view_service, generation=generation_before), frozen)
            self.assertEqual(
                view_service.read_existing(self.owner, self.comparison['id']), metadata
            )
            with self.assertRaises(IM.ConflictError):
                self.freeze(view_service, generation=generation_before + 1)
            with self.assertRaises((IM.ConflictError, PermissionError)):
                view_service.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_tampered_manifest_blob_is_not_trusted_under_its_old_digest(self):
        view_service = self.views_service()
        self.freeze(view_service)
        metadata = view_service.read_existing(self.owner, self.comparison['id'])
        candidate_manifest = metadata['views']['candidate']['manifest_hash']
        original_read = self.assets.blobs.read

        def read_with_tampered_manifest(brain, reference):
            raw = original_read(brain, reference)
            if reference != candidate_manifest:
                return raw
            manifest = json.loads(raw)
            manifest['assets'][0]['content_hash'] = '0' * 64
            return IM._json(manifest).encode()

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read_with_tampered_manifest),
            self.assertRaises((IM.ConflictError, ValueError)),
        ):
            view_service.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_file_swapped_for_an_identical_copy_is_a_different_incarnation(self):
        view_service = self.views_service()
        self.freeze(view_service)
        skill_file = self.f.f.f.skill
        twin = skill_file.with_name('replacement.md')
        twin.write_bytes(skill_file.read_bytes())
        twin.replace(skill_file)
        with self.assertRaises((IM.ConflictError, PermissionError)):
            view_service.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_two_callers_with_one_event_key_get_one_publication(self):
        view_service = self.views_service()
        generation_before = self.generation()
        counts_before = self.counts()
        views_module = importlib.import_module('improvement_views')
        original_capture = views_module.capture_sources
        per_thread = threading.local()
        second_is_capturing = threading.Event()
        first_has_finished = threading.Event()

        def capture_in_lockstep(*args, **kwargs):
            # On its first capture the first caller waits for the second to arrive, and
            # the second waits for the first to finish, so both race on one event key.
            if not getattr(per_thread, 'entered', False):
                per_thread.entered = True
                if per_thread.role == 'first':
                    if not second_is_capturing.wait(10):
                        raise TimeoutError('Second caller never reached actual source capture')
                else:
                    second_is_capturing.set()
                    if not first_has_finished.wait(10):
                        raise TimeoutError('First actual publication never settled')
            return original_capture(*args, **kwargs)

        def freeze_as(role):
            per_thread.role = role
            try:
                return self.freeze(view_service, generation=generation_before)
            finally:
                if role == 'first':
                    first_has_finished.set()

        def run_both_callers():
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(freeze_as, ('first', 'second')))

        with patch.object(views_module, 'capture_sources', side_effect=capture_in_lockstep):
            first_result, second_result = await asyncio.to_thread(run_both_callers)
        self.assertEqual(first_result, second_result)
        self.assertEqual(self.counts(), (2, 2, 1, counts_before[-1]))
        self.assertEqual(self.generation(), generation_before + 1)

    async def test_freeze_and_load_never_decrypt_sealed_inputs_or_expected_answers(self):
        view_service = self.views_service()
        sealed_source_sql = (
            'SELECT DISTINCT s.source_hash FROM improvement_snapshots s '
            'JOIN improvement_case_sources r ON r.snapshot_id=s.id AND r.brain_id=s.brain_id '
            'JOIN improvement_cases c ON c.id=r.case_id AND c.case_set_id=r.case_set_id AND c.brain_id=r.brain_id '
            "WHERE c.split IN ('qualification','regression')"
        )
        with closing(self.assets.store._conn()) as connection:
            off_limits = {row[0] for row in connection.execute(sealed_source_sql)}
            for (case_json,) in connection.execute('SELECT case_json FROM improvement_cases'):
                off_limits.add(json.loads(case_json)['answer_hash'])
        self.assertTrue(off_limits)
        original_read = self.assets.blobs.read

        def read_unless_sealed(brain, digest):
            self.assertNotIn(
                digest, off_limits, 'Source views must not decrypt sealed input or expected answers'
            )
            return original_read(brain, digest)

        with patch.object(self.assets.blobs, 'read', side_effect=read_unless_sealed):
            self.freeze(view_service)
            view_service.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_source_edit_after_both_inserts_rolls_back_the_publication(self):
        view_service = self.views_service()
        counts_before = self.counts()
        generation_before = self.generation()
        original_insert = view_service._insert_view

        def insert_then_edit_protected(connection, row, asset):
            original_insert(connection, row, asset)
            if row['variant'] == 'candidate':
                self.f.f.f.protected.write_bytes(
                    b'Owner source changed after both actual view inserts.\n'
                )

        with (
            patch.object(view_service, '_insert_view', side_effect=insert_then_edit_protected),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.freeze(view_service, generation=generation_before)
        self.assert_nothing_published(view_service, counts_before, generation_before)

    async def test_rows_written_without_a_publication_event_cannot_be_loaded(self):
        view_service = self.views_service()
        capture_sources = importlib.import_module('improvement_view_sources').capture_sources
        snapshot = capture_sources(
            self.f.plans,
            self.semantic_subject,
            self.owner,
            self.comparison['id'],
            self.generation(),
        )
        view_refs = {}
        for variant, row in self.views.items():
            view_refs[variant] = {'view_id': row['id'], 'manifest_hash': row['manifest_hash']}
        proof = view_service._proof(snapshot, {'views': view_refs})
        proof_digest = self.assets.blobs.write(self.owner.brain_id, IM._json(proof).encode())
        binding = dict(self.binding, binding_hash=proof_digest, binding_blob_hash=proof_digest)
        insert_row = fixtures.ViewScopeTests.insert
        with self.assets.store._Tx(self.assets.store) as connection:
            for variant in ('baseline', 'candidate'):
                insert_row(connection, 'improvement_effective_views', self.views[variant])
                insert_row(
                    connection, 'improvement_effective_view_assets', self.view_assets[variant]
                )
            insert_row(connection, 'improvement_comparison_views', binding)
        # Every row, blob and source field here is valid; only the atomic publisher and
        # its event never ran. That gap alone has to keep the view unreachable.
        with self.assertRaisesRegex(PermissionError, 'publication_unavailable'):
            view_service.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_matrix_only_comparison_pin_stays_cold_and_is_never_promoted(self):
        view_service = self.views_service()
        generation_before = self.generation()
        sources_module = importlib.import_module('improvement_view_sources')
        with patch.object(
            sources_module, 'comparison_hash', side_effect=lambda row: row['matrix_hash']
        ):
            frozen = self.freeze(view_service, generation=generation_before)
        metadata = view_service.read_existing(self.owner, self.comparison['id'])
        self.assertEqual(self.freeze(view_service, generation=generation_before), frozen)
        with self.assertRaises(IM.ConflictError):
            view_service.load_current(self.owner, self.comparison['id'], 'candidate')
        self.assertEqual(view_service.read_existing(self.owner, self.comparison['id']), metadata)


def passing_native_checks():
    """Native check records as a clean run reports them: all pass but the observed two."""
    records = []
    for check_id in NATIVE_CHECK_IDS:
        if check_id in OBSERVATION_ONLY_REASONS:
            record = {'verdict': 'unknown', 'reason': OBSERVATION_ONLY_REASONS[check_id]}
        else:
            record = {'verdict': 'pass', 'reason': 'record_pins_match'}
        records.append({'id': check_id, **record})
    return records


class ProbeObservationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('improvement_view_sources'))
        self.gate = importlib.import_module('improvement_view_sources')._probe_observations
        self.evidence = {
            'assessment': {'verdict': 'pass', 'findings': []},
            'owner_assessment': None,
            'dependencies': {'verdict': 'pass'},
            'native_verdict': 'unknown',
            'verdict': 'unknown',
            'native_checks': passing_native_checks(),
        }

    def test_the_two_observed_unknowns_pass_through_and_evidence_is_untouched(self):
        snapshot = copy.deepcopy(self.evidence)
        self.assertEqual(self.gate(self.evidence), OBSERVED_UNKNOWNS)
        self.assertEqual(self.evidence, snapshot)

    def test_incomplete_or_malformed_check_lists_never_authorize_a_probe(self):
        checks = self.evidence['native_checks']
        broken_lists = (
            checks[:-1],
            checks + [checks[0]],
            [*checks[:-1], checks[0]],
            [{'id': 'arbitrary_ready', 'verdict': 'pass'}],
            [*checks[:-1], {'id': 'actual_input_use', 'reason': 'semantic_input_use_unobserved'}],
            [*checks[:-1], None],
        )
        for broken in broken_lists:
            with self.subTest(checks=broken), self.assertRaises(PermissionError):
                self.gate({**self.evidence, 'native_checks': broken})

    def test_owner_pass_does_not_excuse_a_failed_or_unexpected_unknown_check(self):
        self.evidence['owner_assessment'] = {'verdict': 'pass'}
        for position, record in enumerate(self.evidence['native_checks']):
            for verdict in ('fail', 'unknown'):
                if verdict == 'unknown' and record['id'] in OBSERVATION_ONLY_REASONS:
                    continue
                degraded = copy.deepcopy(self.evidence)
                degraded['native_checks'][position]['verdict'] = verdict
                with (
                    self.subTest(identifier=record['id'], verdict=verdict),
                    self.assertRaises(PermissionError),
                ):
                    self.gate(degraded)

    def test_failed_aggregate_or_wrong_observation_reason_still_blocks(self):
        with self.assertRaises(PermissionError):
            self.gate({**self.evidence, 'native_verdict': 'fail'})
        wrong_reason = copy.deepcopy(self.evidence)
        wrong_reason['native_checks'][-1]['reason'] = 'unexplained_unknown'
        with self.assertRaises(PermissionError):
            self.gate(wrong_reason)

    def test_unclear_meaning_needs_the_owner_but_failures_and_unknown_deps_stay_blocked(self):
        for unclear in ('unknown', 'owner_required'):
            pending_owner = copy.deepcopy(self.evidence)
            pending_owner['assessment']['verdict'] = unclear
            with self.assertRaises(PermissionError):
                self.gate(pending_owner)
            pending_owner['owner_assessment'] = {'verdict': 'pass'}
            self.assertEqual(self.gate(pending_owner), OBSERVED_UNKNOWNS)
        still_blocked = (
            ({'verdict': 'fail', 'findings': []}, 'pass'),
            ({'verdict': 'unknown', 'findings': [{'verdict': 'fail'}]}, 'pass'),
            ({'verdict': 'pass', 'findings': []}, 'unknown'),
        )
        for assessment, dependency_verdict in still_blocked:
            overridden = {
                **self.evidence,
                'assessment': assessment,
                'dependencies': {'verdict': dependency_verdict},
                'owner_assessment': {'verdict': 'pass'},
            }
            with self.assertRaises(PermissionError):
                self.gate(overridden)


if __name__ == '__main__':
    unittest.main()
