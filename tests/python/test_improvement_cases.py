"""Trial inputs on a throwaway SQLite store: write-once contracts and snapshots, private answer
splits, and the one-shot qualification claim.

Many other suites build on `ImprovementCaseTests` through its helpers (`contract`, `snapshot`,
`case`, `case_set`, `pins`, `legacy_schema`) and its attributes, and call `digest` and `RS` from
here, so those keep their names, signatures and return shapes.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

TEST_ROOT = Path(tempfile.mkdtemp(prefix='improvement-cases-'))
# Point every state location at the scratch folder before the server modules load.
SCRATCH_LOCATIONS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
)
for variable, folder in SCRATCH_LOCATIONS:
    os.environ[variable] = str(TEST_ROOT / folder)

import resonance_store as RS  # noqa: E402
import improvement_store as IM  # noqa: E402
from improvement_blobs import RevisionBlobs  # noqa: E402

IC = None
if importlib.util.find_spec('improvement_cases'):
    import improvement_cases as IC

M0_WRITE_ONCE = (
    'improvement_revisions',
    'improvement_bundles',
    'improvement_bundle_assets',
    'improvement_events',
)
EXPECTED_BACKUPS = [
    ('improvement_compositions', '.pre-improvement-m2-compose.bak'),
    ('improvement_experiments', '.pre-improvement-m2-experiments.bak'),
    ('improvement_preparations', '.pre-improvement-m2-generated.bak'),
    ('improvement_effective_views', '.pre-improvement-m2-views.bak'),
]
OFF_POLICY = {'mode': 'off', 'version': 4}
UNSAFE_OUTPUT_PATHS = (
    '../answer.json',
    'C:answer.json',
    'C:/answer.json',
    '//server/share',
    'reports\\answer.json',
    'reports/CON.txt',
    'report./answer.json',
    'reports//answer.json',
    'reports/./answer.json',
    'reports/COM¹.txt',
    'reports/LPT²',
    'reports/line\nfeed.txt',
    'reports/CONOUT$',
)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def scalar(db, sql):
    return db.execute(sql).fetchone()[0]


def single_case(snapshot, task):
    """A bare tuning case over one snapshot, with no answer and no checker."""
    return {
        'id': 'case-1',
        'family_key': 'family-1',
        'split': 'tuning',
        'task': task,
        'snapshot_ids': [snapshot['snapshot_id']],
        'answer': {},
        'evaluator_refs': [],
    }


class ImprovementCaseTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IC, 'improvement_cases is missing from the server')
        self.root = Path(tempfile.mkdtemp(prefix='case-', dir=TEST_ROOT))
        self.rs = RS.GoalStore(self.root / 'resonance.sqlite3')
        self.assets = IM.ImprovementStore(self.rs, RevisionBlobs(self.root / 'assets'))
        self.cases = IC.CaseStore(self.assets)
        self.owner = RS.Principal('owner', 'owner', 'brain-a')
        self.other = RS.Principal('owner', 'owner', 'brain-b')

    # Builders other suites reuse

    def contract(self):
        shape_check = {
            'id': 'shape',
            'category': 'mandatory',
            'critical': True,
            'kind': 'json_keys',
            'description': 'Return an object with the value field.',
            'config': {'path': 'answer.json', 'keys': ['value']},
        }
        owner_check = {
            'id': 'content',
            'category': 'business',
            'critical': True,
            'kind': 'owner_confirm',
            'description': 'The value must accurately represent the authorized input.',
            'config': {'path': 'answer.json'},
        }
        return {
            'version': 1,
            'objective': 'Report the authorized input accurately as JSON.',
            'output': {'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
            'criteria': [shape_check, owner_check],
            'primary_metric': {
                'criterion_id': 'content',
                'direction': 'higher',
                'aggregation': 'all_pass',
            },
            'evaluator': {
                'id': 'trial-evaluator',
                'version': '1',
                'hash': digest('host-evaluator-v1'),
            },
            'unknown_conditions': ['missing_artifact', 'config_unknown', 'unverified_installation'],
            'output_hash_policy': 'raw_sha256',
        }

    def snapshot(self, index, *, raw=None, fixture=None, **changes):
        if raw is None:
            raw = f'visible-input-{index}'.encode()
        if fixture is None:
            fixture = raw
        manifest = {
            'version': 1,
            'source_ref': f'source:{index}',
            'source_version': 'v1',
            'captured_at': '2026-10-22T10:00:00+07:00',
            'timezone': 'Asia/Ho_Chi_Minh',
            'data_period': '2026-09',
            'cutoff': '2026-09-30T23:59:59+07:00',
            'schema': 'text/plain',
            'grant_hash': digest('grant-a'),
            'freshness': 'current',
            'redaction': 'none',
            'sufficient_source': True,
        }
        manifest.update(changes)
        return self.cases.put_snapshot(
            self.owner, manifest, raw, fixture, event_key=f'snapshot-{index}'
        )

    def case(self, index, split, **changes):
        snapshot_id = self.snapshot(index)['snapshot_id']
        item = {
            'id': f'case-{index}',
            'family_key': f'family-{index}',
            'split': split,
            'task': f'Report input {index}',
            'snapshot_ids': [snapshot_id],
            'answer': {'expected': f'private-answer-{index}'},
            'evaluator_refs': ['host-checker-v1'],
        }
        item.update(changes)
        return item

    def case_set(self):
        items = [
            self.case(1, 'tuning'),
            self.case(2, 'qualification'),
            self.case(3, 'regression'),
        ]
        stored = self.cases.put_case_set(self.owner, items, 42, event_key='case-set-0001')
        return stored, items

    def _pinned_bundle(self, index, raw):
        """Capture one revision of the report skill and wrap it in a bundle; return its hash."""
        content_hash = sha256(raw)
        source = IM.SourceSnapshot(
            'skill',
            'skills/report/SKILL.md',
            content_hash,
            content_hash,
            True,
            'user_protected',
            'fixture-incarnation',
        )
        revision = self.assets.capture(
            self.owner,
            source,
            raw,
            event_key=f'pin-source-{index}',
            expected_generation=1 if index else None,
        )
        bundle = self.assets.create_bundle(
            self.owner, [revision['revision_id']], event_key=f'pin-bundle-{index}'
        )
        return bundle['manifest_hash']

    def pins(self, case_set, **changes):
        contract = self.cases.put_contract(self.owner, self.contract(), event_key='contract-0001')
        base_hash = self._pinned_bundle(0, b'Owner baseline')
        candidate_hash = self._pinned_bundle(1, b'Owner second revision')
        pinned = {
            'experiment_id': 'experiment-1',
            'base_bundle_hash': base_hash,
            'candidate_bundle_hash': candidate_hash,
            'contract_hash': contract['manifest_hash'],
            'case_set_hash': case_set['manifest_hash'],
            'engine_config_hash': digest('selected-model'),
            'grant_hash': digest('grant-a'),
            'policy_version': 0,
            'scope_hash': digest('scope-a'),
        }
        pinned.update(changes)
        return pinned

    def legacy_schema(self):
        """Lay down the M0 store at version 1 with an off policy at version 4."""
        with self.rs._Tx(self.rs) as db:
            for statement in IM._SCHEMA:
                db.execute(statement)
            IM._immutable_triggers(db, M0_WRITE_ONCE)
            db.execute('INSERT INTO improvement_schema VALUES(1,1)')
            db.execute(
                'INSERT INTO improvement_policies VALUES(?,?,?)', (self.owner.brain_id, 'off', 4)
            )

    def reserve(self, case_set, pins, key):
        return self.cases.reserve_qualification(
            self.owner, case_set['case_set_id'], pins, event_key=key
        )

    def assert_m0_backup(self, path):
        with sqlite3.connect(path) as db:
            self.assertEqual(scalar(db, 'SELECT version FROM improvement_schema'), 1)
            policy = db.execute('SELECT mode,version FROM improvement_policies').fetchone()
            self.assertEqual(policy, ('off', 4))

    # Contracts

    def test_reading_a_missing_contract_creates_no_tables(self):
        with self.assertRaises(PermissionError):
            self.cases.get_contract(self.owner, 'absent-contract')
        lookup = "SELECT name FROM sqlite_master WHERE name='improvement_contracts'"
        with self.rs._conn() as db:
            self.assertIsNone(db.execute(lookup).fetchone())

    def test_contracts_replay_by_content_and_cannot_be_deleted(self):
        draft = self.contract()
        stored = self.cases.put_contract(self.owner, draft, event_key='contract-0001')
        replayed = self.cases.put_contract(
            self.owner, copy.deepcopy(draft), event_key='contract-0001'
        )
        self.assertEqual(stored, replayed)
        fetched = self.cases.get_contract(self.owner, stored['contract_id'])
        self.assertEqual(fetched['contract'], draft)
        flipped = copy.deepcopy(draft)
        flipped['primary_metric']['direction'] = 'lower'
        with self.assertRaises(IM.ConflictError):
            self.cases.put_contract(self.owner, flipped, event_key='contract-0001')
        with self.rs._Tx(self.rs) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('DELETE FROM improvement_contracts WHERE id=?', (stored['contract_id'],))

    def test_objective_output_and_criterion_description_are_required(self):
        for missing in ('objective', 'output', 'description'):
            draft = self.contract()
            if missing == 'description':
                draft['criteria'][1].pop('description', None)
            else:
                draft.pop(missing, None)
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                self.cases.put_contract(self.owner, draft, event_key='missing-public-' + missing)

    def test_public_view_hides_the_private_checker(self):
        self.assertTrue(hasattr(IC, 'public_contract'), 'improvement_cases has no public_contract')
        draft = self.contract()
        checker_hash = digest('private-evaluator-code')
        draft['criteria'][1].update(
            kind='host_checker',
            config={
                'checker_id': 'private-checker',
                'version': 'private-version',
                'hash': checker_hash,
            },
        )
        public = IC.public_contract(draft)
        self.assertEqual(public['objective'], draft['objective'])
        self.assertEqual(public['output'], draft['output'])
        self.assertEqual(public['criteria'][0]['config'], draft['criteria'][0]['config'])
        self.assertEqual(public['criteria'][1]['description'], draft['criteria'][1]['description'])
        self.assertNotIn('private-checker', json.dumps(public))
        self.assertNotIn('private-version', json.dumps(public))
        self.assertNotIn(checker_hash, json.dumps(public))
        # The view is a copy: editing it leaves the owner's contract alone.
        public['criteria'][0]['config']['path'] = 'caller-mutation'
        self.assertEqual(draft['criteria'][0]['config']['path'], 'answer.json')

    def test_output_path_must_stay_portable_and_inside_the_artifact_folder(self):
        self.assertTrue(hasattr(IC, 'output_path'), 'improvement_cases has no output_path')
        self.assertEqual(IC.output_path('reports/answer.json'), 'reports/answer.json')
        for path in UNSAFE_OUTPUT_PATHS:
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, 'invalid_trial_output_path'),
            ):
                IC.output_path(path)

    def test_stored_contract_is_a_snapshot_of_the_callers_dict(self):
        draft = self.contract()
        expected = copy.deepcopy(draft)
        real_hash = IM._hash
        edited = False

        def hash_then_edit(value):
            nonlocal edited
            result = real_hash(value)
            # The first time the contract itself is hashed, scribble on the caller's copy.
            if not edited and isinstance(value, dict) and 'criteria' in value:
                edited = True
                draft['criteria'][1]['config']['path'] = 'different-output.json'
            return result

        with patch.object(IM, '_hash', side_effect=hash_then_edit):
            stored = self.cases.put_contract(self.owner, draft, event_key='mutation-at-boundary')
        self.assertTrue(edited)
        kept = self.cases.get_contract(self.owner, stored['contract_id'])
        self.assertEqual(kept['contract'], expected)
        self.assertEqual(kept['manifest_hash'], real_hash(kept['contract']))

    def test_empty_unsupported_or_ambiguous_contracts_are_refused(self):
        drafts = []
        for field, value in (
            ('criteria', []),
            ('output_hash_policy', 'word_count'),
            ('version', 999),
        ):
            draft = self.contract()
            draft[field] = value
            drafts.append(draft)
        only_one_criterion = self.contract()
        only_one_criterion['criteria'] = only_one_criterion['criteria'][:1]
        drafts.append(only_one_criterion)
        repeated_id = self.contract()
        repeated_id['criteria'][1]['id'] = 'shape'
        drafts.append(repeated_id)
        for index, draft in enumerate(drafts):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.cases.put_contract(self.owner, draft, event_key=f'bad-contract-{index}')

    def test_a_keyword_check_cannot_pass_as_business_correctness(self):
        draft = self.contract()
        draft['criteria'][1] = {
            'id': 'content',
            'category': 'business',
            'critical': True,
            'description': 'Claim business correctness using only a keyword.',
            'kind': 'file_contains',
            'config': {'path': 'answer.json', 'must_contain': ['total']},
        }
        with self.assertRaisesRegex(ValueError, 'business'):
            self.cases.put_contract(self.owner, draft, event_key='structural-not-business')

    def test_policy_off_writes_no_contract_or_snapshot(self):
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key='case-policy-off')
        with self.assertRaises(PermissionError):
            self.cases.put_contract(self.owner, self.contract(), event_key='off-contract-record')
        with self.assertRaises(PermissionError):
            self.snapshot(1)
        with self.rs._conn() as db:
            self.assertEqual(scalar(db, 'SELECT count(*) FROM improvement_contracts'), 0)
            self.assertEqual(scalar(db, 'SELECT count(*) FROM improvement_snapshots'), 0)

    # Snapshots

    def test_a_case_cannot_point_at_another_brains_snapshot(self):
        item = single_case(self.snapshot(1), 'Read source')
        with self.assertRaises(PermissionError):
            self.cases.put_case_set(self.other, [item], 42, event_key='cross-brain-case')

    def test_snapshot_keeps_both_hashes_and_no_plaintext_on_disk(self):
        raw = b'Private source\r\nSecret removed'
        fixture = b'Authorized fixture\r\n'
        snapshot = self.snapshot(1, raw=raw, fixture=fixture, redaction='owner-reviewed')
        self.assertEqual(snapshot['source_hash'], sha256(raw))
        self.assertEqual(snapshot['fixture_hash'], sha256(fixture))
        self.assertNotEqual(snapshot['source_hash'], snapshot['fixture_hash'])
        self.assertEqual(self.assets.blobs.read(self.owner.brain_id, snapshot['source_hash']), raw)
        for encrypted in (self.root / 'assets').rglob('*.enc'):
            self.assertNotIn('Private source', encrypted.read_text())
        metadata = self.cases.get_snapshot(self.owner, snapshot['snapshot_id'])
        self.assertNotIn('Private source', json.dumps(metadata))

    def test_period_timezone_and_source_version_change_the_snapshot_id(self):
        same_bytes = {'raw': b'visible-input-1', 'source_ref': 'source:1'}
        first = self.snapshot(1)
        other_period = self.snapshot(2, data_period='2026-10', **same_bytes)
        other_zone = self.snapshot(3, timezone='UTC', **same_bytes)
        self.assertEqual(first['source_hash'], other_period['source_hash'])
        ids = {first['snapshot_id'], other_period['snapshot_id'], other_zone['snapshot_id']}
        self.assertEqual(len(ids), 3)

    def test_a_snapshot_redacted_past_meaning_cannot_back_a_case(self):
        snapshot = self.snapshot(
            1,
            raw=b'Meaningful source',
            fixture=b'[redacted]',
            sufficient_source=False,
            redaction='insufficient',
        )
        self.assertEqual(snapshot['status'], 'insufficient_source')
        item = single_case(snapshot, 'Use source')
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.cases.put_case_set(self.owner, [item], 42, event_key='insufficient-set')

    # Solver and evaluator views

    def test_solver_view_carries_no_answer_or_checker(self):
        case_set, _items = self.case_set()
        set_id = case_set['case_set_id']
        solver = self.cases.solver_case(self.owner, set_id, 'case-2')
        as_text = json.dumps(solver)
        self.assertIn('visible-input-2', as_text)
        self.assertNotIn('private-answer', as_text)
        self.assertNotIn('host-checker', as_text)
        self.assertNotIn('evaluator_refs', solver)
        graded = self.cases.evaluator_case(self.owner, set_id, 'case-2')
        self.assertEqual(graded['answer']['expected'], 'private-answer-2')
        with self.rs._conn() as db:
            manifest = scalar(db, 'SELECT manifest_json FROM improvement_case_sets')
            self.assertNotIn('private-answer', manifest)

    def test_solver_sees_the_pinned_period_zone_and_version(self):
        case_set, _items = self.case_set()
        solver = self.cases.solver_case(self.owner, case_set['case_set_id'], 'case-2')
        source = solver['fixtures'][0].get('source', {})
        self.assertEqual(source.get('data_period'), '2026-09')
        self.assertEqual(source.get('timezone'), 'Asia/Ho_Chi_Minh')
        self.assertEqual(source.get('source_version'), 'v1')

    def test_losing_the_original_source_blocks_the_case_even_with_a_fixture(self):
        snapshot = self.snapshot(1, raw=b'Original private source', fixture=b'Authorized fixture')
        item = single_case(snapshot, 'Use the fixture')
        stored = self.cases.put_case_set(self.owner, [item], 42, event_key='raw-loss-case-set')
        self.assets.blobs._path(self.owner.brain_id, snapshot['source_hash']).unlink()
        with self.assertRaises(IM.AssetUnavailable):
            self.cases.solver_case(self.owner, stored['case_set_id'], 'case-1')

    def test_wrong_types_deep_inside_are_validation_errors(self):
        draft = self.contract()
        draft['primary_metric']['criterion_id'] = []
        with self.assertRaises(ValueError):
            self.cases.put_contract(self.owner, draft, event_key='bad-nested-metric')
        item = self.case(1, 'tuning')
        item['snapshot_ids'] = [{}]
        with self.assertRaises(ValueError):
            self.cases.put_case_set(self.owner, [item], 42, event_key='bad-nested-snapshot')

    # Upgrading an M0 store

    def test_m0_store_reads_lazily_and_upgrade_keeps_its_policy(self):
        self.legacy_schema()
        self.assertEqual(self.assets.get_policy(self.owner), OFF_POLICY)
        with self.rs._conn() as db:
            self.assertEqual(scalar(db, 'SELECT version FROM improvement_schema'), 1)
        IM.ensure(self.rs)
        self.assertEqual(self.assets.get_policy(self.owner), OFF_POLICY)
        backup = self.root / 'resonance.sqlite3.pre-improvement-m2-experiments.bak'
        self.assertTrue(backup.is_file())
        self.assert_m0_backup(backup)

    def test_broken_m1_upgrade_rolls_back_to_a_working_m0_store(self):
        import improvement_case_schema as schema

        self.legacy_schema()
        broken = (*schema.SCHEMA, 'INVALID M1 MIGRATION')
        with patch.object(schema, 'SCHEMA', broken):
            with self.assertRaises(sqlite3.OperationalError):
                IM.ensure(self.rs)
        self.assertEqual(self.assets.get_policy(self.owner), OFF_POLICY)
        cases_table = "SELECT name FROM sqlite_master WHERE name='improvement_cases'"
        with self.rs._conn() as db:
            self.assertEqual(scalar(db, 'SELECT version FROM improvement_schema'), 1)
            self.assertIsNone(db.execute(cases_table).fetchone())
        IM.ensure(self.rs)
        self.assertEqual(self.assets.get_policy(self.owner)['version'], 4)

    def test_racing_m1_upgrades_back_up_once_and_both_succeed(self):
        self.legacy_schema()
        both_ready = threading.Barrier(2)
        taken = []
        real_backup = self.rs._backup_before

        def slow_backup(*args):
            taken.append(args)
            time.sleep(0.1)
            return real_backup(*args)

        def upgrade(_worker):
            both_ready.wait()
            try:
                IM.ensure(self.rs)
            except Exception as error:
                return type(error).__name__
            return None

        with (
            patch.object(self.rs, '_backup_before', side_effect=slow_backup),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            outcomes = list(pool.map(upgrade, (1, 2)))
        self.assertEqual(outcomes, [None, None])
        self.assertEqual(taken, EXPECTED_BACKUPS)
        for _table, suffix in taken:
            self.assert_m0_backup(self.rs.path.with_name(self.rs.path.name + suffix))
        self.assertEqual(self.assets.get_policy(self.owner), OFF_POLICY)

    # Case sets and qualification

    def test_shared_families_and_shared_sources_are_refused(self):
        first = self.case(1, 'tuning')
        second = self.case(2, 'qualification', family_key=first['family_key'])
        with self.assertRaisesRegex(ValueError, 'family'):
            self.cases.put_case_set(self.owner, [first, second], 42, event_key='family-crossing')
        # A new family name over the very same source is still a duplicate.
        second['family_key'] = 'independent-name'
        second['snapshot_ids'] = list(first['snapshot_ids'])
        second['task'] = 'Paraphrase of the same source'
        with self.assertRaisesRegex(ValueError, 'duplicate|source'):
            self.cases.put_case_set(self.owner, [first, second], 42, event_key='duplicate-source')

    def test_other_brains_and_agents_cannot_open_private_cases(self):
        case_set, _items = self.case_set()
        set_id = case_set['case_set_id']
        agent = RS.Principal('agent', 'owner', self.owner.brain_id)
        for outsider in (self.other, agent):
            with self.assertRaises(PermissionError):
                self.cases.evaluator_case(outsider, set_id, 'case-2')
            with self.assertRaises(PermissionError):
                self.cases.solver_case(outsider, set_id, 'case-2')

    def test_a_claim_resumes_only_on_the_same_pins_and_its_use_is_durable(self):
        case_set, _items = self.case_set()
        pins = self.pins(case_set)
        claim = self.reserve(case_set, pins, 'qual-reserve-1')
        self.assertEqual(claim['status'], 'reserved')
        self.assertEqual(claim, self.reserve(case_set, pins, 'qual-resume-1'))
        swapped = {**pins, 'candidate_bundle_hash': pins['base_bundle_hash']}
        with self.assertRaises(IM.ConflictError):
            self.reserve(case_set, swapped, 'qual-changed-1')
        consumed = self.cases.consume_qualification(
            self.owner, claim['reservation_id'], pins, event_key='qual-consume-1'
        )
        self.assertEqual(consumed['status'], 'consumed')
        # A store opened fresh on the same file replays the same consumption.
        fresh_store = IM.ImprovementStore(
            RS.GoalStore(self.root / 'resonance.sqlite3'), self.assets.blobs
        )
        replayed = IC.CaseStore(fresh_store).consume_qualification(
            self.owner, claim['reservation_id'], pins, event_key='qual-consume-1'
        )
        self.assertEqual(consumed, replayed)

    def test_copying_a_used_case_set_does_not_free_its_families(self):
        case_set, items = self.case_set()
        pins = self.pins(case_set)
        claim = self.reserve(case_set, pins, 'qual-reserve-1')
        self.cases.consume_qualification(
            self.owner, claim['reservation_id'], pins, event_key='qual-consume-1'
        )
        copied = self.cases.put_case_set(self.owner, items, 99, event_key='case-set-clone')
        copy_pins = {
            **pins,
            'experiment_id': 'experiment-2',
            'case_set_hash': copied['manifest_hash'],
        }
        with self.assertRaises(IM.ConflictError):
            self.reserve(copied, copy_pins, 'qual-clone-1')

    def test_a_copy_relabelled_tuning_cannot_reveal_a_held_qualification_case(self):
        case_set, items = self.case_set()
        self.reserve(case_set, self.pins(case_set), 'qual-reserve-1')
        relabelled = copy.deepcopy(items)
        relabelled[1]['split'] = 'tuning'
        copied = self.cases.put_case_set(self.owner, relabelled, 99, event_key='tuning-clone-set')
        with self.assertRaises(IM.ConflictError):
            self.cases.improver_cases(self.owner, copied['case_set_id'])

    def test_a_case_shown_for_tuning_cannot_become_qualification(self):
        case_set, items = self.case_set()
        shown = self.cases.improver_cases(self.owner, case_set['case_set_id'])
        self.assertEqual([item['id'] for item in shown], ['case-1'])
        swapped = copy.deepcopy(items)
        swapped[0]['split'], swapped[1]['split'] = 'qualification', 'tuning'
        copied = self.cases.put_case_set(self.owner, swapped, 99, event_key='exposed-clone-set')
        pins = self.pins(copied)
        with self.assertRaises(IM.ConflictError):
            self.reserve(copied, pins, 'qual-exposed-1')

    def test_two_racing_claims_leave_one_winner(self):
        case_set, _items = self.case_set()
        pins = self.pins(case_set)
        both_ready = threading.Barrier(2)

        def try_claim(worker):
            both_ready.wait()
            own_pins = {**pins, 'experiment_id': f'experiment-{worker}'}
            try:
                return self.reserve(case_set, own_pins, f'race-qualification-{worker}')
            except IM.ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(try_claim, (1, 2)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_bad_pins_are_refused_without_using_up_the_cases(self):
        case_set, _items = self.case_set()
        pins = self.pins(case_set)
        bad_pins = (
            ('contract_hash', digest('missing-contract'), PermissionError),
            ('grant_hash', digest('revoked-grant'), IM.ConflictError),
            ('case_set_hash', digest('changed-case-set'), IM.ConflictError),
            ('policy_version', 1, IM.ConflictError),
        )
        for field, value, error in bad_pins:
            with self.subTest(pin=field), self.assertRaises(error):
                self.reserve(case_set, {**pins, field: value}, f'stale-pin-{field}')
        accepted = self.reserve(case_set, pins, 'valid-after-rejection')
        self.assertEqual(accepted['status'], 'reserved')


if __name__ == '__main__':
    unittest.main()
