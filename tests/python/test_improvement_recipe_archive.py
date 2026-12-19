"""RecipeArchive capture over the real SQL store, Fernet blobs and source owners.

The fixtures are synthetic storage only, so nothing here claims native readiness.
Each capture writes an encrypted manifest pinned to the original sources, and any
drift, revoke or bad readback during the write must leave no recipe behind.
"""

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

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_trial_context import ContextSource, capture_context
from improvement_trial_semantics import capture_semantics
import test_improvement_host_snapshots as sources
import test_improvement_preparation as fixtures
import test_improvement_experiment_selection as selections
import test_improvement_improver_inputs as prepared_inputs

_SEED_SELECTION = selections.ExperimentSelectionTests.seed_technical_complete_cells

PLAN_ID = 'association-experiment'
ANCHOR = b'Retain owner rules.'
FAR_FUTURE = 4000000
THIRTY_DAYS = 2592000
TRIAL_REF_PINS = ('trial_id', 'attempt', 'result_id', 'result_hash', 'request_hash')


def semantic_capture(test, principal, surface, targets):
    """Context capture that also records the owner file as a protected semantic source."""
    observed = capture_context(
        [ContextSource('owner', test.brain, 'owner.md')], surface=surface, complete_plan=True
    )
    owner_file = observed['sources'][0]
    text = test.protected.read_bytes().decode('utf-8')
    protected_source = {
        'kind': 'file',
        'ref': owner_file['ref'],
        'locator': {'root': owner_file['root'], 'relative': owner_file['relative']},
        'role': 'protected',
        'required': True,
        'present': True,
        'identity': owner_file['identity'],
        'hash': owner_file['hash'],
        'projection': text,
        'projection_hash': IM._hash(text),
    }
    return capture_semantics(
        surface={**surface, 'language': 'en'},
        sources=[protected_source],
        content=text,
        complete_plan=True,
    )


def _procedure(cue, procedure, *, applicability=(), exclusions=()):
    return {
        'kind': 'procedure',
        'cue': cue,
        'procedure': procedure,
        'applicability': list(applicability),
        'exclusions': list(exclusions),
        'expires_at': time.time() + FAR_FUTURE,
    }


def _after_write(blobs, side_effect, *, once=False):
    """Blob writer that runs `side_effect(brain)` right after each (or the first) write."""
    real_write = blobs.write
    fired = []

    def write(brain, raw):
        digest = real_write(brain, raw)
        if not (once and fired):
            fired.append(digest)
            side_effect(brain)
        return digest

    return write


def _use_semantic_host(case):
    case.host.context_capture = lambda *args: semantic_capture(case.source, *args)
    from improvement_recipe_archive import RecipeArchive

    case.archive = RecipeArchive(case.plans)


class RecipeArchiveTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_recipe_archive'),
            'Actual encrypted canonical RecipeArchive is absent',
        )
        with patch.object(sources.HostSnapshotTests, 'context_capture', semantic_capture):
            self.f = fixtures.PreparationTests()
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self._adopt_fixture()
        _use_semantic_host(self)
        self.candidate = self.stage('one', 'Check every subtotal.')
        self.decision = _procedure(
            'When checking authorized totals',
            'Count each authorized row once, then check the subtotal.',
            applicability=['Tabular totals'],
            exclusions=['Missing required rows'],
        )

    def _adopt_fixture(self):
        self.source = self.f.f.f
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.store = self.f.store
        self.plans = self.f.plans
        self.host = self.f.host

    def stage(self, suffix, instruction, *, evidence_refs=None):
        """Stage one candidate; the first one also declares the owner's editable region."""
        target = self.source.target
        skill = self.source.skill.read_bytes()
        start = skill.index(ANCHOR)
        if suffix == 'one':
            self.plans.authoring.declare_region(
                self.owner,
                PLAN_ID,
                target['revision_id'],
                start,
                len(skill),
                expected_target_generation=1,
                event_key='archive-owner-region',
            )
        body_patch = {
            'version': 1,
            'target_id': target['target_id'],
            'base_revision_id': target['revision_id'],
            'before_hash': hashlib.sha256(skill).hexdigest(),
            'operation': 'replace_body_region',
            'start': start,
            'end': len(skill),
            'replacement': 'Retain owner rules.\n' + instruction + '\n',
            'hypothesis': 'Count authorized rows.',
            'failure_signature': 'Omitted row.',
            'expected_behavior': 'Every row counted once.',
            'possible_regressions': ['Duplicate row.'],
            'evidence_refs': evidence_refs if evidence_refs is not None else [],
            'angle': 'execution',
        }
        return self.plans.authoring.stage(
            self.owner, PLAN_ID, body_patch, event_key='archive-stage-' + suffix
        )

    def capture(self, *, key='archive-owner-capture', decision=None, **changes):
        candidate_id = changes.pop('candidate_id', self.candidate['candidate_id'])
        generation = changes.pop('expected_generation', 1)
        return self.archive.capture(
            self.owner,
            PLAN_ID,
            candidate_id,
            decision if decision is not None else self.decision,
            expected_generation=generation,
            expected_context_generation=1,
            event_key=key,
            **changes,
        )

    def rows(self, table):
        with closing(self.store._conn()) as db:
            return [dict(row) for row in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]

    def no_publication(self):
        self.assertEqual(self.rows('improvement_recipes'), [])
        capture_events = [
            event
            for event in self.rows('improvement_events')
            if event['operation'] == 'recipe_capture'
        ]
        self.assertFalse(capture_events)

    def manifest(self, saved):
        return json.loads(self.assets.blobs.read(self.owner.brain_id, saved['manifest_hash']))

    def _revoke(self, event_key):
        self.host.revoke(self.owner, PLAN_ID, expected_generation=1, event_key=event_key)

    def test_actual_encrypted_manifest_uses_original_source_pins_and_unverified_grade(self):
        untouched = ('agent_calls', 'improvement_case_exposures', 'improvement_operations')
        snapshot = {table: self.rows(table) for table in untouched}
        saved = self.capture()
        self.assertEqual(
            set(saved),
            {
                'kind',
                'recipe_id',
                'manifest_hash',
                'experiment_id',
                'candidate_id',
                'authority_status',
                'business_proof',
            },
        )
        self.assertRegex(saved['recipe_id'], '^ir_[0-9a-f]{24}$')
        manifest = self.manifest(saved)
        self.assertEqual(
            set(manifest),
            {
                'version',
                'kind',
                'authorship',
                'recipe_id',
                'brain_id',
                'experiment_id',
                'context_id',
                'target_id',
                'base_revision_id',
                'candidate_id',
                'cue',
                'procedure',
                'applicability',
                'exclusions',
                'before_hash',
                'after_hash',
                'patch_hash',
                'provenance_hash',
                'source_basis',
                'source_basis_hash',
                'scope_hash',
                'engine_config',
                'engine_config_hash',
                'owner_rule_hash',
                'target_protected_hash',
                'source_authority_hash',
                'language',
                'trial_refs',
                'comparison',
                'verdict',
                'confidence_basis',
                'checked_at',
                'expires_at',
                'actor',
                'created_at',
            },
        )
        basis = manifest['source_basis']
        self.assertEqual(
            set(basis),
            {
                'version',
                'candidate',
                'context',
                'preparation',
                'candidate_evidence_refs',
                'comparison_ref',
            },
        )
        self.assertEqual(
            set(basis['candidate']),
            {
                'id',
                'context_id',
                'experiment_id',
                'target_id',
                'base_revision_id',
                'base_hash',
                'content_hash',
                'patch_hash',
                'provenance_hash',
                'ordinal',
                'source_authority_hash',
            },
        )
        self.assertEqual(
            set(basis['context']),
            {
                'context_id',
                'binding_hash',
                'scope_hash',
                'grant_hash',
                'context_generation',
                'policy_version',
                'engine_config_hash',
            },
        )
        self.assertEqual(manifest['verdict'], 'untested')
        self.assertEqual(
            manifest['confidence_basis'],
            {
                'attribution': 'not_isolated',
                'candidate_outcome': 'unobserved',
                'evidence_class': 'technical',
                'business_proof': False,
                'transfer': 'unverified',
            },
        )
        self.assertEqual(manifest['authorship'], 'owner_unverified_procedure')
        self.assertEqual(manifest['source_basis_hash'], IM._hash(basis))
        self.assertEqual(manifest['trial_refs'], [])
        self.assertIsNone(basis['preparation'])
        self.assertIsNone(manifest['comparison'])
        self.assertLessEqual(manifest['expires_at'], manifest['checked_at'] + THIRTY_DAYS)
        protected_hash = self.rows('improvement_targets')[0]['protected_hash']
        self.assertEqual(manifest['target_protected_hash'], protected_hash)
        self.assertNotEqual(manifest['owner_rule_hash'], manifest['target_protected_hash'])
        stored = self.assets.blobs._path(self.owner.brain_id, saved['manifest_hash']).read_bytes()
        self.assertTrue(stored.startswith(b'enc:'))
        self.assertNotIn(self.decision['procedure'].encode(), stored)
        self.assertEqual({table: self.rows(table) for table in snapshot}, snapshot)
        self.assertEqual(self.rows('improvement_recipe_states')[0]['generation'], 1)

    def test_second_original_candidate_preserves_own_provenance(self):
        second = self.stage('two', 'Check each selected total twice.')
        saved = self.capture(candidate_id=second['candidate_id'])
        self.assertEqual(self.manifest(saved)['source_basis']['candidate']['ordinal'], 2)

    def test_no_entry_records_only_actual_basis_and_replays_cold(self):
        no_entry = {'kind': 'NO_ENTRY'}
        saved = self.capture(decision=no_entry)
        self.assertEqual(
            set(saved),
            {
                'kind',
                'experiment_id',
                'candidate_id',
                'source_basis_hash',
                'authority_status',
                'business_proof',
            },
        )
        self.assertEqual(self.rows('improvement_recipes'), [])
        self._revoke('archive-revoke-source')
        with (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
            ),
            patch.object(
                self.host, '_snapshot_observe', side_effect=AssertionError('Replay cannot refresh')
            ),
        ):
            self.assertEqual(self.capture(decision=dict(no_entry)), saved)

    def test_changed_payload_conflicts_and_recorded_replay_is_cold_after_off(self):
        saved = self.capture()
        self.source.protected.unlink()
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key='archive-mode-off')
        no_decrypt = AssertionError('Replay cannot decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=no_decrypt):
            self.assertEqual(self.capture(), saved)
            with self.assertRaisesRegex(IM.ConflictError, 'event_payload_conflict'):
                self.capture(decision={**self.decision, 'cue': 'Changed cue'})

    def test_closed_raw_text_and_expiry_validation_precedes_writes(self):
        rejected_changes = (
            {'procedure': ' '},
            {'cue': '\0bad'},
            {'procedure': '\ud800'},
            {'expires_at': True},
            {'expires_at': float('inf')},
            {'verdict': 'helped'},
            {'source_refs': []},
            {'procedure': 'Bearer abcdefghijklmnop1234567890'},
            {'applicability': ['x', 'x']},
            {'exclusions': ['']},
            {'cue': 'x' * 1001},
            {'procedure': 'x' * 16385},
        )
        for change in rejected_changes:
            with self.subTest(change=repr(change)), self.assertRaises(ValueError):
                self.capture(decision={**self.decision, **change})
        self.no_publication()

    def test_source_drift_during_last_blob_write_refuses_all_rows_and_event(self):
        def change_owner_rule(brain):
            self.source.protected.write_bytes(b'Changed protected owner rule.\n')

        drifting = _after_write(self.assets.blobs, change_owner_rule)
        with (
            patch.object(self.assets.blobs, 'write', side_effect=drifting),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture()
        self.no_publication()

    def test_no_entry_final_observation_cannot_publish_stale_decision(self):
        real_observe = self.host._snapshot_observe

        def observe_then_drift(*args):
            real_observe(*args)
            self.source.protected.write_bytes(b'Changed final source.\n')

        with (
            patch.object(self.host, '_snapshot_observe', side_effect=observe_then_drift),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture(decision={'kind': 'NO_ENTRY'})
        self.no_publication()

    def test_old_source_expiry_cannot_restart_at_copy_time(self):
        context_created = self.rows('improvement_trial_contexts')[-1]['created_at']
        just_expired = context_created + THIRTY_DAYS + 1
        with (
            patch('improvement_recipe_archive.time.time', return_value=just_expired),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.no_publication()

    def test_engine_drift_revocation_foreign_and_unsupported_provider_refuse(self):
        from improvement_trial_file_sources import BrainFileFixtures

        # A wrapped observer is no longer the supported provider type.
        wrapped = self.host.fixture_observer
        with (
            patch.object(self.host, 'fixture_observer', wraps=wrapped),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.assertIs(type(self.host.fixture_observer), BrainFileFixtures)
        self.source.engine['reasoning'] = 'high'
        with self.assertRaises(IM.ConflictError):
            self.capture()
        self.source.engine['reasoning'] = 'medium'
        with self.assertRaises(PermissionError):
            self.archive.capture(
                self.source.other,
                PLAN_ID,
                self.candidate['candidate_id'],
                self.decision,
                expected_generation=1,
                expected_context_generation=1,
                event_key='foreign-archive-capture',
            )
        self._revoke('archive-source-revoked')
        with self.assertRaises(PermissionError):
            self.capture()
        self.no_publication()

    def test_generation_and_context_generation_cannot_be_caller_authority(self):
        with self.assertRaises(IM.ConflictError):
            self.capture(expected_generation=2)
        with self.assertRaises((IM.ConflictError, TypeError)):
            self.archive.capture(
                self.owner,
                PLAN_ID,
                self.candidate['candidate_id'],
                self.decision,
                expected_generation=1,
                expected_context_generation=2,
                event_key='archive-wrong-context',
            )
        self.no_publication()

    def test_concurrent_same_event_has_one_immutable_record(self):
        start_together = threading.Barrier(2)

        def capture_in_thread(_):
            start_together.wait(timeout=10)
            return self.capture()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(capture_in_thread, range(2))
        self.assertEqual(first, second)
        self.assertEqual(len(self.rows('improvement_recipes')), 1)

    def test_unknown_capture_cannot_guess_empty_owner_rules(self):
        # Rebuild the fixture with the original v1 context collector, which has no semantics.
        self.f.doCleanups()
        self.f = fixtures.PreparationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self._adopt_fixture()
        from improvement_recipe_archive import RecipeArchive

        self.archive = RecipeArchive(self.plans)
        self.candidate = self.stage('one', 'Check every subtotal.')
        with self.assertRaisesRegex(PermissionError, 'semantic_capture'):
            self.capture()
        self.no_publication()

    def test_policy_off_during_slow_write_and_bad_readback_cannot_publish(self):
        def turn_off(brain):
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='archive-off-during-write'
            )

        with (
            patch.object(
                self.assets.blobs, 'write', side_effect=_after_write(self.assets.blobs, turn_off)
            ),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.no_publication()

    def test_late_holdout_alias_cannot_relabel_tuning_source(self):
        def alias_tuning_case_as_holdout(brain):
            with self.store._Tx(self.store) as tx:
                fingerprint = tx.execute(
                    "SELECT fingerprint FROM improvement_case_families WHERE case_id='case-0' LIMIT 1"
                ).fetchone()[0]
                tx.execute(
                    'INSERT INTO improvement_case_families VALUES(?,?,?,?,?)',
                    (
                        self.f.association['case_set_id'],
                        'case-1',
                        brain,
                        fingerprint,
                        'qualification',
                    ),
                )

        aliasing = _after_write(self.assets.blobs, alias_tuning_case_as_holdout)
        with (
            patch.object(self.assets.blobs, 'write', side_effect=aliasing),
            self.assertRaisesRegex(PermissionError, 'holdout_alias'),
        ):
            self.capture()
        self.no_publication()

    def test_manifest_readback_and_upstream_marker_are_checked_before_publication(self):
        from improvement_harness2_context import GRADER_VERDICT_MARKERS

        with self.assertRaises(ValueError):
            self.capture(decision={**self.decision, 'procedure': GRADER_VERDICT_MARKERS[0]})
        real_read = self.assets.blobs.read
        real_write = self.assets.blobs.write
        written = []

        def remember_write(brain, raw):
            digest = real_write(brain, raw)
            written.append(digest)
            return digest

        def corrupt_last_written(brain, digest):
            payload = real_read(brain, digest)
            return payload + b' ' if written and digest == written[-1] else payload

        with (
            patch.object(self.assets.blobs, 'write', side_effect=remember_write),
            patch.object(self.assets.blobs, 'read', side_effect=corrupt_last_written),
            self.assertRaises(AssetUnavailable),
        ):
            self.capture()
        self.no_publication()


class RecipePreparationTests(unittest.IsolatedAsyncioTestCase):
    factory = prepared_inputs.ImproverInputTests.factory
    prepare = prepared_inputs.ImproverInputTests.prepare
    stage = RecipeArchiveTests.stage
    rows = RecipeArchiveTests.rows
    no_publication = RecipeArchiveTests.no_publication
    manifest = RecipeArchiveTests.manifest

    @classmethod
    def setUpClass(cls):
        import _improvement_history

        history = _improvement_history.load(
            'dbdec4eb', 'improvement_improver_inputs', '_archive_original_improver_inputs'
        )
        cls.original_inputs = history.ImproverInputs

    def setUp(self):
        # The fixture methods are borrowed onto this running async case: a second,
        # hand-run IsolatedAsyncioTestCase would have no runner for doCleanups.
        self.addCleanup(self.source_cleanup_complete)
        with patch.object(sources.HostSnapshotTests, 'context_capture', semantic_capture):
            prepared_inputs.ImproverInputTests.setUp(self)
        self.source = self.f.f.f
        self.store = self.assets.store
        self.plans = self.f.plans
        _use_semantic_host(self)
        self.decision = _procedure('When checking authorized totals', 'Check each subtotal.')

    def source_cleanup_complete(self):
        self.assertFalse(
            self.source.directory._finalizer.alive,
            'Borrowed source directory was not explicitly closed',
        )
        self.assertFalse(
            self.source.root.exists(), 'Borrowed source scratch root remains after cleanup'
        )

    async def prepared(self):
        await self.prepare()
        self.candidate = self.stage('one', 'Check each authorized subtotal.')

    def capture(self, *, decision=None):
        return self.archive.capture(
            self.owner,
            PLAN_ID,
            self.candidate['candidate_id'],
            decision if decision is not None else self.decision,
            expected_generation=3,
            expected_context_generation=1,
            event_key='archive-sealed-preparation',
        )

    def _sealed_trial_id(self):
        return self.sealed['result_refs'][0]['trial_id']

    async def test_exact_real_sealed_results_and_decoded_trace_are_normalized_without_private_text(
        self,
    ):
        await self.prepared()
        manifest = self.manifest(self.capture())
        self.assertEqual(manifest['source_basis']['preparation'], self.sealed)
        self.assertEqual(len(manifest['trial_refs']), 1)
        recorded = manifest['trial_refs'][0]
        sealed_ref = self.sealed['result_refs'][0]
        self.assertEqual(
            {pin: recorded[pin] for pin in TRIAL_REF_PINS},
            {pin: sealed_ref[pin] for pin in TRIAL_REF_PINS},
        )
        normalized = self.rows('improvement_recipe_trial_refs')[0]
        self.assertEqual(normalized['trace_hash'], recorded['trace_hash'])
        self.assertEqual(normalized['trace_count'], recorded['trace_count'])
        self.assertEqual(normalized['position'], 0)
        serialized = IM._json(manifest)
        self.assertNotIn('synthetic preparation baseline', serialized)
        self.assertNotIn('private-owner-answer', serialized)
        self.assertEqual(manifest['verdict'], 'untested')

    async def test_preparation_exists_but_unsealed_is_not_absent(self):
        self.candidate = self.stage('one', 'Check every subtotal.')
        with self.assertRaises(IM.ConflictError):
            self.archive.capture(
                self.owner,
                PLAN_ID,
                self.candidate['candidate_id'],
                self.decision,
                expected_generation=2,
                expected_context_generation=1,
                event_key='archive-unsealed-preparation',
            )
        self.no_publication()

    async def test_original_candidate_evidence_deduplicates_only_exact_sealed_pins(self):
        await self.prepared()
        evidence = [{'kind': 'tuning_trial', 'id': self._sealed_trial_id()}]
        self.candidate = self.stage(
            'two', 'Check the original sealed subtotal.', evidence_refs=copy.deepcopy(evidence)
        )
        manifest = self.manifest(self.capture())
        self.assertEqual(len(manifest['trial_refs']), 1)
        self.assertEqual(manifest['source_basis']['candidate_evidence_refs'], evidence)

    async def test_shared_history_keeps_original_sealed_proposer_bytes_and_recipes_empty(self):
        await self.prepared()
        historical = self.original_inputs(self.plans).build(
            self.owner, PLAN_ID, expected_generation=3
        )
        current = self.archive.inputs.build(self.owner, PLAN_ID, expected_generation=3)
        self.assertEqual(current, historical)
        self.assertEqual(current['data']['recipes'], [])
        stored_input = self.assets.blobs.read(self.owner.brain_id, current['input_blob_hash'])
        self.assertEqual(stored_input, IM._json(historical['data']).encode('utf-8'))

    async def test_changed_original_result_pointer_during_blob_write_refuses(self):
        await self.prepared()

        def reevaluate_trial(brain):
            trial = self.trials.get(self.owner, self.admitted.trial_id)
            self.trials.reevaluate(
                self.owner,
                self.admitted.trial_id,
                1,
                expected_generation=trial['generation'],
                event_key='archive-reevaluation-during-write',
                checker_registry={},
            )

        reevaluating = _after_write(self.assets.blobs, reevaluate_trial, once=True)
        with (
            patch.object(self.assets.blobs, 'write', side_effect=reevaluating),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture()
        self.no_publication()

    async def test_late_trace_during_blob_write_and_no_entry_final_guard_refuse(self):
        await self.prepared()
        late_packet = {
            'version': 1,
            'sequence': 999,
            'type': 'worker_error',
            'reason': 'late_exit',
            'error_type': 'RuntimeError',
        }

        def append_late_trace(brain):
            self.trials.append_observation(
                self.owner,
                self.admitted.trial_id,
                dict(late_packet),
                lease_token=self.original_writer,
                attempt=1,
                late=True,
            )

        appending = _after_write(self.assets.blobs, append_late_trace, once=True)
        with (
            patch.object(self.assets.blobs, 'write', side_effect=appending),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture()
        self.no_publication()


def traced_selection_cells(fixture, **kwargs):
    """Seed the selection cells, then give each stored result one real encrypted trace packet."""
    from improvement_trial_evidence import _packet

    _SEED_SELECTION(fixture, **kwargs)
    brain = fixture.owner.brain_id
    blobs = fixture.assets.blobs
    with closing(fixture.store._conn()) as db:
        seeded = [
            dict(row)
            for row in db.execute(
                'SELECT r.* FROM improvement_trial_results r '
                'JOIN improvement_experiment_trial_links l ON l.trial_id=r.trial_id AND l.brain_id=r.brain_id '
                'WHERE l.comparison_id=? AND r.brain_id=?',
                (fixture.h.comparison['id'], brain),
            )
        ]
    traced = []
    for stored in seeded:
        report = json.loads(blobs.read(brain, stored['blob_hash']))
        _, encoded = _packet(
            {
                'version': 1,
                'sequence': 1,
                'type': 'worker_error',
                'reason': 'synthetic_storage_observation',
                'error_type': 'SyntheticFixture',
            }
        )
        packet_hash = blobs.write(brain, encoded)
        report['trace'] = {'count': 1, 'last_sequence': 1, 'hash': IM._hash([[1, packet_hash]])}
        report_hash = blobs.write(brain, IM._json(report).encode())
        traced.append((stored, packet_hash, report_hash))
    with fixture.store._Tx(fixture.store) as tx:
        for stored, packet_hash, report_hash in traced:
            trial_id = stored['trial_id']
            result_id = stored['id'] + '_traced'
            now = time.time()
            tx.execute(
                'INSERT INTO improvement_trial_observations VALUES(?,?,1,1,?,?,?,0,?)',
                (trial_id, brain, 'worker_error', packet_hash, IM._json([packet_hash]), now),
            )
            tx.execute(
                'INSERT INTO improvement_trial_results VALUES(?,?,?,?,?,?,?)',
                (result_id, trial_id, brain, 1, report_hash, report_hash, now),
            )
            pointer = {'result_id': result_id, 'result_hash': report_hash, 'blob_hash': report_hash}
            tx.execute(
                'UPDATE improvement_trial_attempts SET result_json=? WHERE trial_id=? AND brain_id=? AND attempt=1',
                (IM._json(pointer), trial_id, brain),
            )


class RecipeComparisonTests(unittest.TestCase):
    rows = RecipeArchiveTests.rows
    no_publication = RecipeArchiveTests.no_publication
    manifest = RecipeArchiveTests.manifest

    def setUp(self):
        import test_improvement_experiment_selection as selections

        class TracedSelection(selections.ExperimentSelectionTests):
            seed_technical_complete_cells = traced_selection_cells

        with patch.object(sources.HostSnapshotTests, 'context_capture', semantic_capture):
            self.fixture = TracedSelection()
            self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.owner = self.fixture.owner
        self.assets = self.fixture.assets
        self.store = self.fixture.store
        self.plans = self.fixture.h.h.plans()
        self.host = self.plans.host
        self.source = self.fixture.h.h.f
        _use_semantic_host(self)
        self.candidate = self.fixture.h.h.h.candidate
        self.decision = _procedure('When checking totals', 'Check all authorized subtotals.')
        self.generation = self.fixture.saved['generation']

    def capture(self):
        return self.archive.capture(
            self.owner,
            PLAN_ID,
            self.candidate['candidate_id'],
            self.decision,
            expected_generation=self.generation,
            expected_context_generation=1,
            event_key='archive-observed-procedure',
        )

    def test_selection_win_never_certifies_transferable_procedure_as_helped(self):
        self.generation = self.fixture.select()['generation']
        manifest = self.manifest(self.capture())
        self.assertEqual(manifest['verdict'], 'confounded')
        self.assertTrue(manifest['comparison']['summary']['selection_supported'])
        self.assertEqual(manifest['confidence_basis']['candidate_outcome'], 'eligible')
        self.assertFalse(manifest['confidence_basis']['business_proof'])
        self.assertEqual(len(manifest['trial_refs']), 2)
        self.assertEqual(len(self.rows('improvement_recipe_trial_refs')), 2)

    def test_latest_incomplete_publication_cannot_fall_back_to_old_favorable_report(self):
        self.generation = self.fixture.incomplete_then_restore()['generation']
        with self.assertRaises((PermissionError, IM.ConflictError, AssetUnavailable)):
            self.capture()
        self.no_publication()

    def test_new_report_during_slow_manifest_write_is_fenced(self):
        def publish_newer_report(brain):
            self.fixture.reports.create(
                self.owner,
                self.fixture.h.comparison['id'],
                expected_generation=self.generation,
                event_key='archive-later-report',
            )

        republishing = _after_write(self.assets.blobs, publish_newer_report, once=True)
        with (
            patch.object(self.assets.blobs, 'write', side_effect=republishing),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture()
        self.no_publication()


if __name__ == '__main__':
    unittest.main()
