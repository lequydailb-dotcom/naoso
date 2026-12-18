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
import test_improvement_host_snapshots as sources
import test_improvement_preparation as fixture_module
import test_improvement_experiment_selection as selection_module
import test_improvement_improver_inputs as prepared_module

_SEED_SELECTION = selection_module.ExperimentSelectionTests.seed_technical_complete_cells


def semantic_capture(test, principal, surface, targets):
    seen = capture_context(
        [ContextSource('owner', test.brain, 'owner.md')], surface=surface, complete_plan=True
    )
    entry = seen['sources'][0]
    content_text = test.protected.read_bytes().decode('utf-8')
    return capture_semantics(
        surface={**surface, 'language': 'en'},
        sources=[
            {
                'kind': 'file',
                'ref': entry['ref'],
                'locator': {'root': entry['root'], 'relative': entry['relative']},
                'role': 'protected',
                'required': True,
                'present': True,
                'identity': entry['identity'],
                'hash': entry['hash'],
                'projection': content_text,
                'projection_hash': improvement_store_mod._hash(content_text),
            }
        ],
        content=content_text,
        complete_plan=True,
    )


class RecipeArchiveTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_recipe_archive'),
            'Actual encrypted canonical RecipeArchive is absent',
        )
        with patch.object(sources.HostSnapshotTests, 'context_capture', semantic_capture):
            self.f = fixture_module.PreparationTests()
            self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.source = self.f.f.f
        self.owner, self.assets, self.store = self.f.owner, self.f.assets, self.f.store
        self.plans, self.host = self.f.plans, self.f.host
        self.host.context_capture = lambda *positional: semantic_capture(self.source, *positional)
        from improvement_recipe_archive import RecipeArchive

        self.archive = RecipeArchive(self.plans)
        self.candidate = self.stage('one', 'Check every subtotal.')
        self.decision = {
            'kind': 'procedure',
            'cue': 'When checking authorized totals',
            'procedure': 'Count each authorized row once, then check the subtotal.',
            'applicability': ['Tabular totals'],
            'exclusions': ['Missing required rows'],
            'expires_at': time.time() + 4000000,
        }

    def stage(self, suffix, instruction, *, evidence_refs=None):
        unparsed = self.source.skill.read_bytes()
        begin = unparsed.index(b'Retain owner rules.')
        if suffix == 'one':
            self.plans.authoring.declare_region(
                self.owner,
                'association-experiment',
                self.source.target['revision_id'],
                begin,
                len(unparsed),
                expected_target_generation=1,
                event_key='archive-owner-region',
            )
        return self.plans.authoring.stage(
            self.owner,
            'association-experiment',
            {
                'version': 1,
                'target_id': self.source.target['target_id'],
                'base_revision_id': self.source.target['revision_id'],
                'before_hash': hashlib.sha256(unparsed).hexdigest(),
                'operation': 'replace_body_region',
                'start': begin,
                'end': len(unparsed),
                'replacement': 'Retain owner rules.\n' + instruction + '\n',
                'hypothesis': 'Count authorized rows.',
                'failure_signature': 'Omitted row.',
                'expected_behavior': 'Every row counted once.',
                'possible_regressions': ['Duplicate row.'],
                'evidence_refs': [] if evidence_refs is None else evidence_refs,
                'angle': 'execution',
            },
            event_key='archive-stage-' + suffix,
        )

    def capture(self, *, key='archive-owner-capture', decision=None, **changes):
        return self.archive.capture(
            self.owner,
            'association-experiment',
            changes.pop('candidate_id', self.candidate['candidate_id']),
            self.decision if decision is None else decision,
            expected_generation=changes.pop('expected_generation', 1),
            expected_context_generation=1,
            event_key=key,
            **changes,
        )

    def rows(self, table):
        with closing(self.store._conn()) as conn:
            return [
                dict(db_row)
                for db_row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')
            ]

    def no_publication(self):
        self.assertEqual(self.rows('improvement_recipes'), [])
        self.assertFalse(
            [
                db_row
                for db_row in self.rows('improvement_events')
                if db_row['operation'] == 'recipe_capture'
            ]
        )

    def manifest(self, saved):
        return json.loads(self.assets.blobs.read(self.owner.brain_id, saved['manifest_hash']))

    def test_actual_encrypted_manifest_uses_original_source_pins_and_unverified_grade(self):
        earlier = {
            relation: self.rows(relation)
            for relation in ('agent_calls', 'improvement_case_exposures', 'improvement_operations')
        }
        persisted = self.capture()
        self.assertEqual(
            set(persisted),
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
        self.assertRegex(persisted['recipe_id'], '^ir_[0-9a-f]{24}$')
        spec = self.manifest(persisted)
        self.assertEqual(
            set(spec),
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
        self.assertEqual(
            set(spec['source_basis']),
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
            set(spec['source_basis']['candidate']),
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
            set(spec['source_basis']['context']),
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
        self.assertEqual(spec['verdict'], 'untested')
        self.assertEqual(
            spec['confidence_basis'],
            {
                'attribution': 'not_isolated',
                'candidate_outcome': 'unobserved',
                'evidence_class': 'technical',
                'business_proof': False,
                'transfer': 'unverified',
            },
        )
        self.assertEqual(spec['authorship'], 'owner_unverified_procedure')
        self.assertEqual(
            spec['source_basis_hash'], improvement_store_mod._hash(spec['source_basis'])
        )
        self.assertEqual(spec['trial_refs'], [])
        self.assertIsNone(spec['source_basis']['preparation'])
        self.assertIsNone(spec['comparison'])
        self.assertLessEqual(spec['expires_at'], spec['checked_at'] + 2592000)
        self.assertEqual(
            spec['target_protected_hash'], self.rows('improvement_targets')[0]['protected_hash']
        )
        self.assertNotEqual(spec['owner_rule_hash'], spec['target_protected_hash'])
        ciphertext = self.assets.blobs._path(
            self.owner.brain_id, persisted['manifest_hash']
        ).read_bytes()
        self.assertTrue(ciphertext.startswith(b'enc:'))
        self.assertNotIn(self.decision['procedure'].encode(), ciphertext)
        self.assertEqual({relation: self.rows(relation) for relation in earlier}, earlier)
        self.assertEqual(self.rows('improvement_recipe_states')[0]['generation'], 1)

    def test_second_original_contender_retains_own_provenance(self):
        contender = self.stage('two', 'Check each selected total twice.')
        persisted = self.capture(candidate_id=contender['candidate_id'])
        self.assertEqual(self.manifest(persisted)['source_basis']['candidate']['ordinal'], 2)

    def test_no_entry_records_only_actual_basis_and_replays_fresh(self):
        persisted = self.capture(decision={'kind': 'NO_ENTRY'})
        self.assertEqual(
            set(persisted),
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
        self.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='archive-revoke-source',
        )
        with (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
            ),
            patch.object(
                self.host, '_snapshot_observe', side_effect=AssertionError('Replay cannot refresh')
            ),
        ):
            self.assertEqual(self.capture(decision={'kind': 'NO_ENTRY'}), persisted)

    def test_changed_payload_conflicts_and_recorded_rerun_is_fresh_after_off(self):
        persisted = self.capture()
        self.source.protected.unlink()
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key='archive-mode-off')
        with patch.object(
            self.assets.blobs, 'read', side_effect=AssertionError('Replay cannot decrypt')
        ):
            self.assertEqual(self.capture(), persisted)
            with self.assertRaisesRegex(
                improvement_store_mod.ConflictError, 'event_payload_conflict'
            ):
                self.capture(decision={**self.decision, 'cue': 'Changed cue'})

    def test_closed_raw_text_and_lapse_validation_precedes_writes(self):
        for delta in (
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
        ):
            with self.subTest(change=repr(delta)), self.assertRaises(ValueError):
                self.capture(decision={**self.decision, **delta})
        self.no_publication()

    def test_source_deviation_during_last_blob_write_declines_all_rows_and_event(self):
        do_write = self.assets.blobs.write

        def wander(brain, raw):
            checksum = do_write(brain, raw)
            self.source.protected.write_bytes(b'Changed protected owner rule.\n')
            return checksum

        with (
            patch.object(self.assets.blobs, 'write', side_effect=wander),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            self.capture()
        self.no_publication()

    def test_no_entry_last_observation_may_not_publish_stale_decision(self):
        observe = self.host._snapshot_observe

        def wander(*positional):
            observe(*positional)
            self.source.protected.write_bytes(b'Changed final source.\n')

        with (
            patch.object(self.host, '_snapshot_observe', side_effect=wander),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            self.capture(decision={'kind': 'NO_ENTRY'})
        self.no_publication()

    def test_old_source_lapse_may_not_restart_at_copy_time(self):
        made = self.rows('improvement_trial_contexts')[-1]['created_at']
        with (
            patch('improvement_recipe_archive.time.time', return_value=made + 2592001),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.no_publication()

    def test_engine_deviation_withdrawal_alien_and_unsupported_provider_decline(self):
        from improvement_trial_file_sources import BrainFileFixtures

        with (
            patch.object(self.host, 'fixture_observer', wraps=self.host.fixture_observer),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.assertIs(type(self.host.fixture_observer), BrainFileFixtures)
        self.source.engine['reasoning'] = 'high'
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.capture()
        self.source.engine['reasoning'] = 'medium'
        with self.assertRaises(PermissionError):
            self.archive.capture(
                self.source.other,
                'association-experiment',
                self.candidate['candidate_id'],
                self.decision,
                expected_generation=1,
                expected_context_generation=1,
                event_key='foreign-archive-capture',
            )
        self.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='archive-source-revoked',
        )
        with self.assertRaises(PermissionError):
            self.capture()
        self.no_publication()

    def test_generation_and_context_generation_may_not_be_caller_authority(self):
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.capture(expected_generation=2)
        with self.assertRaises((improvement_store_mod.ConflictError, TypeError)):
            self.archive.capture(
                self.owner,
                'association-experiment',
                self.candidate['candidate_id'],
                self.decision,
                expected_generation=1,
                expected_context_generation=2,
                event_key='archive-wrong-context',
            )
        self.no_publication()

    def test_parallel_same_event_has_one_immutable_record(self):
        gate = threading.Barrier(2)

        def capture(_):
            gate.wait(timeout=10)
            return self.capture()

        with ThreadPoolExecutor(max_workers=2) as collection:
            vals = list(collection.map(capture, range(2)))
        self.assertEqual(vals[0], vals[1])
        self.assertEqual(len(self.rows('improvement_recipes')), 1)

    def test_unrecognized_grab_may_not_guess_empty_owner_rules(self):
        # Open one more real source context with the first-version collector.
        self.f.doCleanups()
        self.f = fixture_module.PreparationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.source = self.f.f.f
        self.owner, self.assets, self.store = self.f.owner, self.f.assets, self.f.store
        self.plans, self.host = self.f.plans, self.f.host
        from improvement_recipe_archive import RecipeArchive

        self.archive = RecipeArchive(self.plans)
        self.candidate = self.stage('one', 'Check every subtotal.')
        with self.assertRaisesRegex(PermissionError, 'semantic_capture'):
            self.capture()
        self.no_publication()

    def test_policy_off_during_sluggish_write_and_bad_readback_may_not_publish(self):
        do_write = self.assets.blobs.write

        def off(brain, raw):
            checksum = do_write(brain, raw)
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='archive-off-during-write'
            )
            return checksum

        with (
            patch.object(self.assets.blobs, 'write', side_effect=off),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.no_publication()

    def test_tardy_holdout_alias_may_not_relabel_tuning_source(self):
        do_write = self.assets.blobs.write

        def alias(brain, raw):
            checksum = do_write(brain, raw)
            with self.store._Tx(self.store) as conn:
                secret = conn.execute(
                    "SELECT fingerprint FROM improvement_case_families WHERE case_id='case-0' LIMIT 1"
                ).fetchone()[0]
                conn.execute(
                    'INSERT INTO improvement_case_families VALUES(?,?,?,?,?)',
                    (self.f.association['case_set_id'], 'case-1', brain, secret, 'qualification'),
                )
            return checksum

        with (
            patch.object(self.assets.blobs, 'write', side_effect=alias),
            self.assertRaisesRegex(PermissionError, 'holdout_alias'),
        ):
            self.capture()
        self.no_publication()

    def test_manifest_readback_and_upstream_flag_are_checked_before_publication(self):
        from improvement_harness2_context import GRADER_VERDICT_MARKERS

        with self.assertRaises(ValueError):
            self.capture(decision={**self.decision, 'procedure': GRADER_VERDICT_MARKERS[0]})
        read, do_write = self.assets.blobs.read, self.assets.blobs.write
        manifest_digest = None

        def written(brain, raw):
            nonlocal manifest_digest
            manifest_digest = do_write(brain, raw)
            return manifest_digest

        def altered(brain, digest):
            item_value = read(brain, digest)
            return item_value + b' ' if digest == manifest_digest else item_value

        with (
            patch.object(self.assets.blobs, 'write', side_effect=written),
            patch.object(self.assets.blobs, 'read', side_effect=altered),
            self.assertRaises(AssetUnavailable),
        ):
            self.capture()
        self.no_publication()


class RecipePreparationTests(unittest.IsolatedAsyncioTestCase):
    factory = prepared_module.ImproverInputTests.factory
    prepare = prepared_module.ImproverInputTests.prepare
    stage = RecipeArchiveTests.stage
    rows = RecipeArchiveTests.rows
    no_publication = RecipeArchiveTests.no_publication
    manifest = RecipeArchiveTests.manifest

    @classmethod
    def setUpClass(cls):
        import _improvement_history

        imported_module = _improvement_history.load(
            'dbdec4eb', 'improvement_improver_inputs', '_archive_original_improver_inputs'
        )
        cls.original_inputs = imported_module.ImproverInputs

    def setUp(self):
        # Lend the methods to this running async case. A second hand-made
        # IsolatedAsyncioTestCase has no runner and so cannot run doCleanups.
        self.addCleanup(self.source_teardown_finished)
        with patch.object(sources.HostSnapshotTests, 'context_capture', semantic_capture):
            prepared_module.ImproverInputTests.setUp(self)
        self.source = self.f.f.f
        self.store, self.plans = self.assets.store, self.f.plans
        self.host.context_capture = lambda *positional: semantic_capture(self.source, *positional)
        from improvement_recipe_archive import RecipeArchive

        self.archive = RecipeArchive(self.plans)
        self.decision = {
            'kind': 'procedure',
            'cue': 'When checking authorized totals',
            'procedure': 'Check each subtotal.',
            'applicability': [],
            'exclusions': [],
            'expires_at': time.time() + 4000000,
        }

    def source_teardown_finished(self):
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
            'association-experiment',
            self.candidate['candidate_id'],
            self.decision if decision is None else decision,
            expected_generation=3,
            expected_context_generation=1,
            event_key='archive-sealed-preparation',
        )

    async def test_exact_genuine_sealed_results_and_decoded_trace_are_normalized_without_private_text(
        self,
    ):
        await self.prepared()
        persisted = self.capture()
        spec = self.manifest(persisted)
        self.assertEqual(spec['source_basis']['preparation'], self.sealed)
        self.assertEqual(len(spec['trial_refs']), 1)
        observed_value = spec['trial_refs'][0]
        sealed = self.sealed['result_refs'][0]
        self.assertEqual(
            {
                lookup_key: observed_value[lookup_key]
                for lookup_key in (
                    'trial_id',
                    'attempt',
                    'result_id',
                    'result_hash',
                    'request_hash',
                )
            },
            {
                lookup_key: sealed[lookup_key]
                for lookup_key in (
                    'trial_id',
                    'attempt',
                    'result_id',
                    'result_hash',
                    'request_hash',
                )
            },
        )
        canonical = self.rows('improvement_recipe_trial_refs')[0]
        self.assertEqual(canonical['trace_hash'], observed_value['trace_hash'])
        self.assertEqual(canonical['trace_count'], observed_value['trace_count'])
        self.assertEqual(canonical['position'], 0)
        self.assertNotIn('synthetic preparation baseline', improvement_store_mod._json(spec))
        self.assertNotIn('private-owner-answer', improvement_store_mod._json(spec))
        self.assertEqual(spec['verdict'], 'untested')

    async def test_preparation_exists_but_unsealed_is_not_absent(self):
        self.candidate = self.stage('one', 'Check every subtotal.')
        with self.assertRaises(improvement_store_mod.ConflictError):
            self.archive.capture(
                self.owner,
                'association-experiment',
                self.candidate['candidate_id'],
                self.decision,
                expected_generation=2,
                expected_context_generation=1,
                event_key='archive-unsealed-preparation',
            )
        self.no_publication()

    async def test_original_contender_proof_deduplicates_only_exact_sealed_pins(self):
        await self.prepared()
        self.candidate = self.stage(
            'two',
            'Check the original sealed subtotal.',
            evidence_refs=[
                {'kind': 'tuning_trial', 'id': self.sealed['result_refs'][0]['trial_id']}
            ],
        )
        spec = self.manifest(self.capture())
        self.assertEqual(len(spec['trial_refs']), 1)
        self.assertEqual(
            spec['source_basis']['candidate_evidence_refs'],
            [{'kind': 'tuning_trial', 'id': self.sealed['result_refs'][0]['trial_id']}],
        )

    async def test_shared_history_holds_original_sealed_proposer_bytes_and_recipes_empty(self):
        await self.prepared()
        pristine = self.original_inputs(self.plans).build(
            self.owner, 'association-experiment', expected_generation=3
        )
        present = self.archive.inputs.build(
            self.owner, 'association-experiment', expected_generation=3
        )
        self.assertEqual(present, pristine)
        self.assertEqual(present['data']['recipes'], [])
        self.assertEqual(
            self.assets.blobs.read(self.owner.brain_id, present['input_blob_hash']),
            improvement_store_mod._json(pristine['data']).encode('utf-8'),
        )

    async def test_changed_original_result_pointer_during_blob_write_declines(self):
        await self.prepared()
        do_write = self.assets.blobs.write
        changed = False

        def reevaluate(brain, raw):
            nonlocal changed
            checksum = do_write(brain, raw)
            if not changed:
                changed = True
                present = self.trials.get(self.owner, self.admitted.trial_id)
                self.trials.reevaluate(
                    self.owner,
                    self.admitted.trial_id,
                    1,
                    expected_generation=present['generation'],
                    event_key='archive-reevaluation-during-write',
                    checker_registry={},
                )
            return checksum

        with (
            patch.object(self.assets.blobs, 'write', side_effect=reevaluate),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            self.capture()
        self.no_publication()

    async def test_tardy_trace_during_blob_write_and_no_entry_last_guard_decline(self):
        await self.prepared()
        do_write = self.assets.blobs.write
        appended = False

        def tardy(brain, raw):
            nonlocal appended
            checksum = do_write(brain, raw)
            if not appended:
                appended = True
                self.trials.append_observation(
                    self.owner,
                    self.admitted.trial_id,
                    {
                        'version': 1,
                        'sequence': 999,
                        'type': 'worker_error',
                        'reason': 'late_exit',
                        'error_type': 'RuntimeError',
                    },
                    lease_token=self.original_writer,
                    attempt=1,
                    late=True,
                )
            return checksum

        with (
            patch.object(self.assets.blobs, 'write', side_effect=tardy),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            self.capture()
        self.no_publication()


def traced_selection_cells(fixture, **named):
    """Add real encrypted packets to the labelled synthetic storage reports."""
    from improvement_trial_evidence import _packet

    _SEED_SELECTION(fixture, **named)
    with closing(fixture.store._conn()) as conn:
        seeded = [
            dict(db_row)
            for db_row in conn.execute(
                'SELECT r.* FROM improvement_trial_results r '
                'JOIN improvement_experiment_trial_links l ON l.trial_id=r.trial_id AND l.brain_id=r.brain_id '
                'WHERE l.comparison_id=? AND r.brain_id=?',
                (fixture.h.comparison['id'], fixture.owner.brain_id),
            )
        ]
    waiting = []
    for outcome in seeded:
        item_value = json.loads(
            fixture.assets.blobs.read(fixture.owner.brain_id, outcome['blob_hash'])
        )
        frame, encoded = _packet(
            {
                'version': 1,
                'sequence': 1,
                'type': 'worker_error',
                'reason': 'synthetic_storage_observation',
                'error_type': 'SyntheticFixture',
            }
        )
        checksum = fixture.assets.blobs.write(fixture.owner.brain_id, encoded)
        item_value['trace'] = {
            'count': 1,
            'last_sequence': 1,
            'hash': improvement_store_mod._hash([[1, checksum]]),
        }
        blob = fixture.assets.blobs.write(
            fixture.owner.brain_id, improvement_store_mod._json(item_value).encode()
        )
        waiting.append((outcome, checksum, blob))
    with fixture.store._Tx(fixture.store) as conn:
        for outcome, checksum, blob in waiting:
            experiment, result_id = outcome['trial_id'], outcome['id'] + '_traced'
            stamp = time.time()
            conn.execute(
                'INSERT INTO improvement_trial_observations VALUES(?,?,1,1,?,?,?,0,?)',
                (
                    experiment,
                    fixture.owner.brain_id,
                    'worker_error',
                    checksum,
                    improvement_store_mod._json([checksum]),
                    stamp,
                ),
            )
            conn.execute(
                'INSERT INTO improvement_trial_results VALUES(?,?,?,?,?,?,?)',
                (result_id, experiment, fixture.owner.brain_id, 1, blob, blob, stamp),
            )
            conn.execute(
                'UPDATE improvement_trial_attempts SET result_json=? WHERE trial_id=? AND brain_id=? AND attempt=1',
                (
                    improvement_store_mod._json(
                        {'result_id': result_id, 'result_hash': blob, 'blob_hash': blob}
                    ),
                    experiment,
                    fixture.owner.brain_id,
                ),
            )


class RecipeComparisonTests(unittest.TestCase):
    rows = RecipeArchiveTests.rows
    no_publication = RecipeArchiveTests.no_publication
    manifest = RecipeArchiveTests.manifest

    def setUp(self):
        import test_improvement_experiment_selection as selections

        class TracedSelection(selection_module.ExperimentSelectionTests):
            seed_technical_complete_cells = traced_selection_cells

        with patch.object(sources.HostSnapshotTests, 'context_capture', semantic_capture):
            self.fixture = TracedSelection()
            self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.owner, self.assets, self.store = (
            self.fixture.owner,
            self.fixture.assets,
            self.fixture.store,
        )
        self.plans = self.fixture.h.h.plans()
        self.host = self.plans.host
        self.source = self.fixture.h.h.f
        self.host.context_capture = lambda *positional: semantic_capture(self.source, *positional)
        from improvement_recipe_archive import RecipeArchive

        self.archive = RecipeArchive(self.plans)
        self.candidate = self.fixture.h.h.h.candidate
        self.decision = {
            'kind': 'procedure',
            'cue': 'When checking totals',
            'procedure': 'Check all authorized subtotals.',
            'applicability': [],
            'exclusions': [],
            'expires_at': time.time() + 4000000,
        }
        self.generation = self.fixture.saved['generation']

    def capture(self):
        return self.archive.capture(
            self.owner,
            'association-experiment',
            self.candidate['candidate_id'],
            self.decision,
            expected_generation=self.generation,
            expected_context_generation=1,
            event_key='archive-observed-procedure',
        )

    def test_selection_win_never_certifies_transferable_procedure_as_helped(self):
        selected = self.fixture.select()
        self.generation = selected['generation']
        persisted = self.capture()
        spec = self.manifest(persisted)
        self.assertEqual(spec['verdict'], 'confounded')
        self.assertTrue(spec['comparison']['summary']['selection_supported'])
        self.assertEqual(spec['confidence_basis']['candidate_outcome'], 'eligible')
        self.assertFalse(spec['confidence_basis']['business_proof'])
        self.assertEqual(len(spec['trial_refs']), 2)
        self.assertEqual(len(self.rows('improvement_recipe_trial_refs')), 2)

    def test_latest_incomplete_publication_may_not_fall_back_to_old_favorable_report(self):
        fresher = self.fixture.incomplete_then_restore()
        self.generation = fresher['generation']
        with self.assertRaises(
            (PermissionError, improvement_store_mod.ConflictError, AssetUnavailable)
        ):
            self.capture()
        self.no_publication()

    def test_new_report_during_sluggish_manifest_write_is_fenced(self):
        do_write = self.assets.blobs.write
        changed = False

        def republish(brain, raw):
            nonlocal changed
            checksum = do_write(brain, raw)
            if not changed:
                changed = True
                self.fixture.reports.create(
                    self.owner,
                    self.fixture.h.comparison['id'],
                    expected_generation=self.generation,
                    event_key='archive-later-report',
                )
            return checksum

        with (
            patch.object(self.assets.blobs, 'write', side_effect=republish),
            self.assertRaises(improvement_store_mod.ConflictError),
        ):
            self.capture()
        self.no_publication()
