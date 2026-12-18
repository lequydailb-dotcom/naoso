"""Source and semantic authority plus atomic publication of isolated views, for real."""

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
        module = importlib.import_module('improvement_views')
        return module.EffectiveViews(self.f.plans, self.semantic_subject)

    def generation(self):
        with closing(self.assets.store._conn()) as conn:
            return conn.execute(
                'SELECT generation FROM improvement_experiments WHERE id=? AND brain_id=?',
                (self.comparison['experiment_id'], self.owner.brain_id),
            ).fetchone()[0]

    def freeze(self, subject, *, generation=None, key='owner-freeze-actual-views'):
        return subject.freeze_comparison(
            self.owner,
            self.comparison['id'],
            expected_generation=self.generation() if generation is None else generation,
            event_key=key,
        )

    def counts(self):
        with closing(self.assets.store._conn()) as conn:
            return tuple(
                conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in (
                    'improvement_effective_views',
                    'improvement_effective_view_assets',
                    'improvement_comparison_views',
                    'agent_calls',
                )
            )


class EffectiveViewOriginTests(SourceFixture, unittest.IsolatedAsyncioTestCase):
    async def test_host_freezes_real_pair_and_resolves_exact_authorized_bytes(self):
        unit = self.views_service()
        prior, tallies, epoch = self.f.f.f.skill.read_bytes(), self.counts(), self.generation()
        outcome = self.freeze(unit)
        self.assertEqual(self.counts(), (2, 2, 1, tallies[-1]))
        self.assertEqual(outcome['generation'], epoch + 1)
        self.assertEqual(self.generation(), epoch + 1)
        baseline = unit.load_current(self.owner, self.comparison['id'], 'baseline')
        nominee = unit.load_current(self.owner, self.comparison['id'], 'candidate')
        self.assertEqual(baseline.content, prior)
        self.assertEqual(
            nominee.content,
            self.assets.blobs.read(self.owner.brain_id, self.proposal['content_hash']),
        )
        self.assertNotEqual(baseline.content, nominee.content)
        self.assertEqual(baseline.manifest['target'], nominee.manifest['target'])
        self.assertEqual(baseline.manifest['comparison_hash'], comparison_hash(self.comparison))
        self.assertEqual(baseline.manifest['semantic'], nominee.manifest['semantic'])
        self.assertEqual(self.f.f.f.skill.read_bytes(), prior)
        self.assertEqual(
            self.semantic_subject.current_evidence(self.owner, self.proposal['id'])['verdict'],
            'unknown',
        )
        self.assertEqual(
            self.f.plans.authoring.records.get(self.owner, self.proposal['id'])['semantic_status'],
            'unreviewed',
        )

    async def test_source_change_during_encrypted_write_cannot_publish_any_pair_or_event(self):
        unit, tallies, epoch = self.views_service(), self.counts(), self.generation()
        write, modified = self.assets.blobs.write, False

        def skew(brain, raw):
            nonlocal modified
            outcome = write(brain, raw)
            val = json.loads(raw)
            if (
                val.get('evidence_class') == 'technical'
                and val.get('variant') == 'baseline'
                and not modified
            ):
                modified = True
                self.f.f.f.skill.write_bytes(
                    self.f.f.f.skill.read_bytes() + b'\nUnreviewed source change.\n'
                )
            return outcome

        with (
            patch.object(self.assets.blobs, 'write', side_effect=skew),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.freeze(unit, generation=epoch)
        self.assertTrue(modified)
        self.assertEqual(self.counts(), tallies)
        self.assertEqual(self.generation(), epoch)
        self.assertIsNone(unit.read_existing(self.owner, self.comparison['id']))

    async def test_second_insert_failure_rolls_back_views_assets_binding_event_and_generation(self):
        unit, tallies, epoch = self.views_service(), self.counts(), self.generation()
        add = unit._insert_view

        def fail_next(connection, row, asset):
            if row['variant'] == 'candidate':
                raise sqlite3.OperationalError('actual second view publication failed')
            return add(connection, row, asset)

        with (
            patch.object(unit, '_insert_view', side_effect=fail_next),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.freeze(unit, generation=epoch)
        self.assertEqual(self.counts(), tallies)
        self.assertEqual(self.generation(), epoch)
        with closing(self.assets.store._conn()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM improvement_events WHERE operation='comparison_views_freeze'"
                ).fetchone()[0],
                0,
            )
        self.freeze(unit, generation=epoch)
        self.assertEqual(self.counts()[:3], (2, 2, 1))

    async def test_exact_event_replay_and_cold_metadata_survive_off_and_revocation_without_decryption(
        self,
    ):
        unit, epoch = self.views_service(), self.generation()
        outcome = self.freeze(unit, generation=epoch)
        meta_info = unit.read_existing(self.owner, self.comparison['id'])
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='views-policy-off-after-publication'
        )
        self.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='views-revoke-after-publication',
        )
        with (
            patch.object(
                self.assets.blobs, 'read', side_effect=AssertionError('Cold replay cannot decrypt')
            ),
            patch.object(
                self.host,
                '_snapshot_observe',
                side_effect=AssertionError('Cold replay cannot observe'),
            ),
        ):
            self.assertEqual(self.freeze(unit, generation=epoch), outcome)
            self.assertEqual(unit.read_existing(self.owner, self.comparison['id']), meta_info)
            with self.assertRaises(IM.ConflictError):
                self.freeze(unit, generation=epoch + 1)
            with self.assertRaises((IM.ConflictError, PermissionError)):
                unit.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_changed_encrypted_manifest_is_never_resolved_under_its_old_hash(self):
        unit = self.views_service()
        self.freeze(unit)
        meta_info = unit.read_existing(self.owner, self.comparison['id'])
        checksum = meta_info['views']['candidate']['manifest_hash']
        read = self.assets.blobs.read

        def damaged(brain, reference):
            plain = read(brain, reference)
            if reference == checksum:
                val = json.loads(plain)
                val['assets'][0]['content_hash'] = '0' * 64
                return IM._json(val).encode()
            return plain

        with (
            patch.object(self.assets.blobs, 'read', side_effect=damaged),
            self.assertRaises((IM.ConflictError, ValueError)),
        ):
            unit.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_same_bytes_replaced_source_cannot_reuse_frozen_incarnation(self):
        unit = self.views_service()
        self.freeze(unit)
        location = self.f.f.f.skill
        substitute = location.with_name('replacement.md')
        substitute.write_bytes(location.read_bytes())
        substitute.replace(location)
        with self.assertRaises((IM.ConflictError, PermissionError)):
            unit.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_concurrent_same_event_replays_when_other_writer_publishes_during_source_capture(
        self,
    ):
        unit, epoch, tallies = self.views_service(), self.generation(), self.counts()
        module = importlib.import_module('improvement_views')
        capture, nearby = module.capture_sources, threading.local()
        next_joined, leading_done = threading.Event(), threading.Event()

        def postponed(*args, **kwargs):
            if not getattr(nearby, 'entered', False):
                nearby.entered = True
                if nearby.role == 'first':
                    if not next_joined.wait(10):
                        raise TimeoutError('Second caller never reached actual source capture')
                else:
                    next_joined.set()
                    if not leading_done.wait(10):
                        raise TimeoutError('First actual publication never settled')
            return capture(*args, **kwargs)

        def run(role):
            nearby.role = role
            try:
                return self.freeze(unit, generation=epoch)
            finally:
                if role == 'first':
                    leading_done.set()

        def both():
            with ThreadPoolExecutor(max_workers=2) as reservoir:
                return list(reservoir.map(run, ('first', 'second')))

        with patch.object(module, 'capture_sources', side_effect=postponed):
            outcomes = await asyncio.to_thread(both)
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(self.counts(), (2, 2, 1, tallies[-1]))
        self.assertEqual(self.generation(), epoch + 1)

    async def test_source_view_freeze_and_load_never_decrypt_holdout_inputs_or_any_expected_answers(
        self,
    ):
        unit = self.views_service()
        with closing(self.assets.store._conn()) as conn:
            barred = {
                row[0]
                for row in conn.execute(
                    'SELECT DISTINCT s.source_hash FROM improvement_snapshots s '
                    'JOIN improvement_case_sources r ON r.snapshot_id=s.id AND r.brain_id=s.brain_id '
                    'JOIN improvement_cases c ON c.id=r.case_id AND c.case_set_id=r.case_set_id AND c.brain_id=r.brain_id '
                    "WHERE c.split IN ('qualification','regression')"
                )
            }
            barred.update(
                json.loads(row[0])['answer_hash']
                for row in conn.execute('SELECT case_json FROM improvement_cases')
            )
        self.assertTrue(barred)
        read = self.assets.blobs.read

        def guarded(brain, digest):
            self.assertNotIn(
                digest, barred, 'Source views must not decrypt sealed input or expected answers'
            )
            return read(brain, digest)

        with patch.object(self.assets.blobs, 'read', side_effect=guarded):
            self.freeze(unit)
            unit.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_source_change_after_both_view_inserts_rolls_back_the_whole_publication(self):
        unit, tallies, epoch = self.views_service(), self.counts(), self.generation()
        add = unit._insert_view

        def alter_after_add(connection, record, resource):
            add(connection, record, resource)
            if record['variant'] == 'candidate':
                self.f.f.f.protected.write_bytes(
                    b'Owner source changed after both actual view inserts.\n'
                )

        with (
            patch.object(unit, '_insert_view', side_effect=alter_after_add),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.freeze(unit, generation=epoch)
        self.assertEqual(self.counts(), tallies)
        self.assertEqual(self.generation(), epoch)
        self.assertIsNone(unit.read_existing(self.owner, self.comparison['id']))

    async def test_scoped_encrypted_sql_metadata_without_actual_publication_event_is_not_resolvable(
        self,
    ):
        unit = self.views_service()
        capture = importlib.import_module('improvement_view_sources').capture_sources
        snapshot = capture(
            self.f.plans,
            self.semantic_subject,
            self.owner,
            self.comparison['id'],
            self.generation(),
        )
        views = {
            variant: {'view_id': row['id'], 'manifest_hash': row['manifest_hash']}
            for variant, row in self.views.items()
        }
        proof = unit._proof(snapshot, {'views': views})
        checksum = self.assets.blobs.write(self.owner.brain_id, IM._json(proof).encode())
        binding = {**self.binding, 'binding_hash': checksum, 'binding_blob_hash': checksum}
        with self.assets.store._Tx(self.assets.store) as conn:
            for flavor in ('baseline', 'candidate'):
                fixtures.ViewScopeTests.insert(
                    conn, 'improvement_effective_views', self.views[flavor]
                )
                fixtures.ViewScopeTests.insert(
                    conn, 'improvement_effective_view_assets', self.view_assets[flavor]
                )
            fixtures.ViewScopeTests.insert(conn, 'improvement_comparison_views', binding)
        # A negative history that is incomplete on purpose, not a fake Trial or ready bit: every
        # SQL/blob/source field is valid, yet no atomic publisher or event ever ran.
        with self.assertRaisesRegex(PermissionError, 'publication_unavailable'):
            unit.load_current(self.owner, self.comparison['id'], 'candidate')

    async def test_older_matrix_only_comparison_pin_stays_cold_and_cannot_be_promoted(self):
        unit, epoch = self.views_service(), self.generation()
        module = importlib.import_module('improvement_view_sources')
        with patch.object(module, 'comparison_hash', side_effect=lambda row: row['matrix_hash']):
            outcome = self.freeze(unit, generation=epoch)
        meta_info = unit.read_existing(self.owner, self.comparison['id'])
        self.assertEqual(self.freeze(unit, generation=epoch), outcome)
        with self.assertRaises(IM.ConflictError):
            unit.load_current(self.owner, self.comparison['id'], 'candidate')
        self.assertEqual(unit.read_existing(self.owner, self.comparison['id']), meta_info)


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
            'native_checks': [
                {'id': key, 'verdict': 'pass', 'reason': 'record_pins_match'}
                for key in (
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
            ],
        }
        for record in self.evidence['native_checks']:
            if record['id'] in ('actual_reasoning', 'actual_input_use'):
                record.update(
                    verdict='unknown',
                    reason={
                        'actual_reasoning': 'native_reasoning_unobserved',
                        'actual_input_use': 'semantic_input_use_unobserved',
                    }[record['id']],
                )

    def test_two_observation_unknowns_remain_unknown_without_mutating_c_evidence(self):
        prior = copy.deepcopy(self.evidence)
        self.assertEqual(self.gate(self.evidence), ('actual_input_use', 'actual_reasoning'))
        self.assertEqual(self.evidence, prior)

    def test_missing_duplicate_unrecognized_or_malformed_records_cannot_authorize_probe(self):
        initial = self.evidence['native_checks']
        for verifications in (
            initial[:-1],
            initial + [initial[0]],
            [*initial[:-1], initial[0]],
            [{'id': 'arbitrary_ready', 'verdict': 'pass'}],
            [*initial[:-1], {'id': 'actual_input_use', 'reason': 'semantic_input_use_unobserved'}],
            [*initial[:-1], None],
        ):
            with self.subTest(checks=verifications), self.assertRaises(PermissionError):
                self.gate({**self.evidence, 'native_checks': verifications})

    def test_owner_pass_cannot_waive_any_native_failure_or_other_native_unknown(self):
        self.evidence['owner_assessment'] = {'verdict': 'pass'}
        for position, initial in enumerate(self.evidence['native_checks']):
            for ruling in ('fail', 'unknown'):
                if ruling == 'unknown' and initial['id'] in (
                    'actual_reasoning',
                    'actual_input_use',
                ):
                    continue
                modified = copy.deepcopy(self.evidence)
                modified['native_checks'][position]['verdict'] = ruling
                with (
                    self.subTest(identifier=initial['id'], verdict=ruling),
                    self.assertRaises(PermissionError),
                ):
                    self.gate(modified)

    def test_negative_native_aggregate_and_observation_reason_mismatch_are_not_waived(self):
        with self.assertRaises(PermissionError):
            self.gate({**self.evidence, 'native_verdict': 'fail'})
        modified = copy.deepcopy(self.evidence)
        modified['native_checks'][-1]['reason'] = 'unexplained_unknown'
        with self.assertRaises(PermissionError):
            self.gate(modified)

    def test_unknown_meaning_requires_owner_and_negative_or_dependency_unknown_still_blocks(self):
        for ruling in ('unknown', 'owner_required'):
            modified = copy.deepcopy(self.evidence)
            modified['assessment']['verdict'] = ruling
            with self.assertRaises(PermissionError):
                self.gate(modified)
            modified['owner_assessment'] = {'verdict': 'pass'}
            self.assertEqual(self.gate(modified), ('actual_input_use', 'actual_reasoning'))
        for assessment, requirements in (
            ({'verdict': 'fail', 'findings': []}, 'pass'),
            ({'verdict': 'unknown', 'findings': [{'verdict': 'fail'}]}, 'pass'),
            ({'verdict': 'pass', 'findings': []}, 'unknown'),
        ):
            modified = {
                **self.evidence,
                'assessment': assessment,
                'dependencies': {'verdict': requirements},
                'owner_assessment': {'verdict': 'pass'},
            }
            with self.assertRaises(PermissionError):
                self.gate(modified)


if __name__ == '__main__':
    unittest.main()
