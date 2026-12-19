"""The current schema keeps released A authoring plus the real M1 trial and ledger history."""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_candidate_schema as CANDIDATES
import improvement_case_schema as CASES
import improvement_store as IM
import improvement_trial_schema as TRIALS
import test_improvement_trial_admission as fixtures
from improvement_candidate_records import CandidateRecords
from improvement_skill_candidates import SkillCandidates

if importlib.util.find_spec('improvement_experiments'):
    import improvement_experiment_schema as EXPERIMENTS
    from improvement_experiments import ExperimentRecords
else:
    ExperimentRecords = EXPERIMENTS = None

EXPERIMENT = 'association-experiment'
CORE_TABLES = (
    'improvement_revisions',
    'improvement_bundles',
    'improvement_bundle_assets',
    'improvement_events',
)
PIN_KEYS = ('engine_config_hash', 'grant_hash', 'scope_hash', 'policy_version')
BINDING_KEYS = ('binding_hash', *PIN_KEYS)
EXPECTED_BACKUPS = [
    ('improvement_compositions', '.pre-improvement-m2-compose.bak'),
    ('improvement_experiments', '.pre-improvement-m2-experiments.bak'),
    ('improvement_preparations', '.pre-improvement-m2-generated.bak'),
    ('improvement_effective_views', '.pre-improvement-m2-views.bak'),
]
RUNTIME_DOWN = 'runtime_unavailable'


def schema4_ensure(store):
    """Lay down the four released schema blocks; an existing (maybe newer) DB is left alone."""
    with store._Tx(store) as conn:
        probe = "SELECT 1 FROM sqlite_master WHERE name='improvement_schema'"
        if conn.execute(probe).fetchone():
            return
        released = (
            (IM._SCHEMA, CORE_TABLES),
            (CASES.SCHEMA, CASES.IMMUTABLE),
            (TRIALS.SCHEMA, TRIALS.IMMUTABLE),
            (CANDIDATES.SCHEMA, CANDIDATES.IMMUTABLE),
        )
        for statements, frozen_tables in released:
            for sql in statements:
                conn.execute(sql)
            IM._immutable_triggers(conn, frozen_tables)
        conn.execute('INSERT INTO improvement_schema VALUES(1,4)')


def blocker(code=RUNTIME_DOWN, fingerprint='a' * 64):
    return {'code': code, 'fingerprint': fingerprint}


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        with patch.object(IM, 'ensure', side_effect=schema4_ensure):
            admission_case = fixtures.AdmissionTests()
            admission_case.setUp()
            self.addCleanup(admission_case.doCleanups)
            self.h = admission_case
            self.f = admission_case.f.f
            self.assets = self.f.assets
            self.store = self.f.database
            self.owner = self.f.owner
            # Availability is synthetic; the reservation, request, call and holdout claim are real.
            self.admitted = admission_case.admit()
            self.candidate = self.stage_legacy_candidate()
        self.before = self.history()

    def stage_legacy_candidate(self):
        skill_bytes = self.f.skill.read_bytes()
        region_start = skill_bytes.index(b'Retain owner rules.')
        region_end = len(skill_bytes)
        target = self.f.target
        authoring = SkillCandidates(self.assets, pack_state_dir=self.f.root / 'packs')
        authoring.declare_region(
            self.owner,
            EXPERIMENT,
            target['revision_id'],
            region_start,
            region_end,
            expected_target_generation=1,
            event_key='legacy-a-edit-region',
        )
        proposal = {
            'version': 1,
            'target_id': target['target_id'],
            'base_revision_id': target['revision_id'],
            'before_hash': hashlib.sha256(skill_bytes).hexdigest(),
            'operation': 'replace_body_region',
            'start': region_start,
            'end': region_end,
            'replacement': 'Retain owner rules.\nCheck every subtotal.\n',
            'hypothesis': 'Count all authorized rows.',
            'failure_signature': 'Omitted row.',
            'expected_behavior': 'Each row counted once.',
            'possible_regressions': ['Duplicate row.'],
            'evidence_refs': [],
            'angle': 'execution',
        }
        return authoring.stage(self.owner, EXPERIMENT, proposal, event_key='legacy-a-stage')

    # --- helpers other suites rely on ------------------------------------------------

    def history(self):
        listing = (
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND (name LIKE 'improvement_%' OR name='agent_calls') ORDER BY name"
        )
        snapshot = {}
        with closing(self.store._conn()) as conn:
            for (table,) in conn.execute(listing).fetchall():
                if table == 'improvement_schema':
                    continue
                rows = conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid')
                snapshot[table] = [tuple(row) for row in rows]
        return snapshot

    def records(self):
        self.assertIsNotNone(ExperimentRecords, 'Durable owner experiment records are absent')
        return ExperimentRecords(self.assets)

    def definition(self):
        request = self.admitted.request
        pins = request['pins']
        public = self.h.public
        with closing(self.store._conn()) as conn:
            context = conn.execute(
                'SELECT * FROM improvement_trial_contexts WHERE id=?',
                (self.h.f.binding['context_id'],),
            ).fetchone()
        spec = dict(
            version=1,
            experiment_id=EXPERIMENT,
            context_id=context['id'],
            target_id=self.f.target['target_id'],
            base_revision_id=self.f.target['revision_id'],
            base_hash=self.candidate['base_hash'],
            base_generation=1,
            base_bundle_id=public['base_bundle_id'],
            base_bundle_hash=pins['base_bundle_hash'],
            contract_id=public['contract_id'],
            contract_hash=pins['contract_hash'],
            case_set_id=request['case_set_id'],
            case_set_hash=pins['case_set_hash'],
            baseline_context_hash=request['baseline_context_hash'],
            binding_hash=context['binding_hash'],
        )
        spec.update({key: pins[key] for key in PIN_KEYS})
        spec.update(
            context_generation=1,
            repeat_policy={'kind': 'feasibility', 'repeats': 1},
            timeout_seconds=120,
            endpoint={'kind': 'binary_all_pass', 'criterion_id': 'content', 'direction': 'higher'},
            decision_policy={'id': 'paired-skill-v1', 'version': 1, 'multiple_tests': 1},
            evaluator=self.h.f.contract['evaluator'],
            evidence_class='technical',
        )
        return spec

    def create(self, key='owner-experiment-create', **changes):
        store = self.records()
        self.assertTrue(
            callable(getattr(store, 'create', None)), 'Durable experiment creation is absent'
        )
        return store.create(
            self.owner,
            {**self.definition(), **changes},
            expected_context_generation=1,
            event_key=key,
        )

    # --- local helpers -----------------------------------------------------------

    def no_decrypt(self, message):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    def assert_untouched_schema4(self):
        self.assertEqual(IM._schema_version(self.store), 4)
        self.assertEqual(self.history(), self.before)

    def assert_prior_history_kept(self):
        current = self.history()
        self.assertEqual({table: current[table] for table in self.before}, self.before)

    def block(self, store, experiment_id, generation, key, reason=None):
        return store.block(
            self.owner,
            experiment_id,
            reason or blocker(),
            expected_generation=generation,
            event_key=key,
        )

    def stop(
        self, store, experiment_id, generation, key, kind='cancelled', reason='owner_requested'
    ):
        return store.begin_stop(
            self.owner,
            experiment_id,
            kind=kind,
            reason=reason,
            expected_generation=generation,
            event_key=key,
        )

    def resume(self, store, experiment_id, fingerprint, generation, key):
        return store.resume(
            self.owner,
            experiment_id,
            observed_fingerprint=fingerprint,
            expected_generation=generation,
            event_key=key,
        )

    # --- cases -------------------------------------------------------------------

    def test_cold_metadata_on_schema4_neither_migrates_nor_decrypts(self):
        store = self.records()
        with self.no_decrypt('Cold reads cannot decrypt'):
            self.assertEqual(store.list(self.owner), {'items': [], 'next_cursor': None})
            with self.assertRaises(PermissionError):
                store.get(self.owner, EXPERIMENT)
        self.assert_untouched_schema4()

    def test_upgrading_keeps_the_real_a_and_m1_history(self):
        IM.ensure(self.store)
        self.assertEqual(
            IM._schema_version(self.store),
            IM.SCHEMA_VERSION,
            'Current migration must retain experiment history',
        )
        self.assert_prior_history_kept()
        stored_candidate = CandidateRecords(self.assets).get(
            self.owner, self.candidate['candidate_id']
        )
        self.assertEqual(stored_candidate, self.candidate)
        trial = self.h.admission.trials.get(self.owner, self.admitted.trial_id)
        self.assertEqual(trial['request'], self.admitted.request)
        db_path = self.store.path
        backup = db_path.with_name(db_path.name + '.pre-improvement-m2-experiments.bak')
        self.assertTrue(backup.is_file())
        with closing(sqlite3.connect(backup)) as old_db:
            schema_row = old_db.execute('SELECT version FROM improvement_schema').fetchone()
            self.assertEqual(schema_row[0], 4)
            candidate_row = old_db.execute('SELECT id FROM improvement_skill_candidates').fetchone()
            self.assertEqual(candidate_row[0], self.candidate['candidate_id'])
        fingerprint = hashlib.sha256(backup.read_bytes()).hexdigest()
        IM.ensure(self.store)
        self.assertEqual(hashlib.sha256(backup.read_bytes()).hexdigest(), fingerprint)

    def test_two_parallel_upgrades_make_exactly_one_full_set_of_backups(self):
        both_ready = threading.Barrier(2)
        taken = []
        real_backup = self.store._backup_before

        def record_backup(*args):
            taken.append(args)
            return real_backup(*args)

        def upgrade(_):
            both_ready.wait()
            IM.ensure(self.store)

        with (
            patch.object(self.store, '_backup_before', side_effect=record_backup),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            list(pool.map(upgrade, (1, 2)))
        self.assertEqual(taken, EXPECTED_BACKUPS)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        self.assert_prior_history_kept()

    def test_a_failing_migration_rolls_back_every_new_table_and_trigger(self):
        self.assertIsNotNone(EXPERIMENTS, 'Experiment migration is absent')
        broken_schema = (*EXPERIMENTS.SCHEMA, 'INVALID EXPERIMENT MIGRATION')
        with patch.object(EXPERIMENTS, 'SCHEMA', broken_schema):
            with self.assertRaises(sqlite3.OperationalError):
                IM.ensure(self.store)
        self.assert_untouched_schema4()
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)

    def test_an_unknown_future_schema_is_refused_with_no_backup_or_change(self):
        with self.store._Tx(self.store) as conn:
            conn.execute('UPDATE improvement_schema SET version=999')
        untouched = AssertionError('Unknown schema must remain untouched')
        with patch.object(self.store, '_backup_before', side_effect=untouched):
            with self.assertRaises(IM.SchemaError):
                IM.ensure(self.store)
        self.assertEqual(self.history(), self.before)

    def test_create_is_atomic_replays_exactly_and_keeps_metadata_cold(self):
        made = self.create()
        state = (made['phase'], made['generation'], made['authority_status'])
        self.assertEqual(state, ('proposed', 1, 'not_checked'))
        self.assertEqual(self.create(), made)
        self.assertNotIn(str(self.f.brain), json.dumps(made))
        snapshot = self.history()
        with self.no_decrypt('Metadata cannot decrypt'):
            self.assertEqual(self.records().get(self.owner, made['experiment_id']), made)
            self.assertEqual(self.records().list(self.owner)['items'], [made])
        self.assertEqual(self.history(), snapshot)
        with self.assertRaises(IM.ConflictError):
            self.create(timeout_seconds=119)

    def test_an_unrelated_case_set_or_a_foreign_owner_cannot_create(self):
        store = self.records()
        self.assertTrue(
            callable(getattr(store, 'create', None)), 'Durable experiment creation is absent'
        )
        spec = self.definition()
        wrong_parts = (
            {'case_set_id': 'another-case-set'},
            {'context_id': self.f.binding['context_id']},
            {'grant_hash': 'f' * 64},
            {'contract_hash': 'f' * 64},
        )
        for changes in wrong_parts:
            with (
                self.subTest(changes=changes),
                self.assertRaises((PermissionError, IM.ConflictError)),
            ):
                store.create(
                    self.owner,
                    {**spec, **changes},
                    expected_context_generation=1,
                    event_key='invalid-experiment-create',
                )
        with self.assertRaises(PermissionError):
            store.create(
                self.f.other,
                spec,
                expected_context_generation=1,
                event_key='foreign-experiment-create',
            )
        self.assertEqual(store.list(self.owner)['items'], [])

    def test_block_resume_and_stop_keep_generation_and_old_replays(self):
        made = self.create()
        store = self.records()
        experiment_id = made['experiment_id']
        blocked = self.block(store, experiment_id, 1, 'block-experiment-runtime')
        self.assertEqual(
            (blocked['phase'], blocked['generation'], blocked['resume_from']),
            ('blocked', 2, 'proposed'),
        )
        # Same fingerprint means nothing changed, so there is nothing to resume on.
        with self.assertRaises(IM.ConflictError):
            self.resume(store, experiment_id, 'a' * 64, 2, 'resume-unchanged-runtime')
        resumed = self.resume(store, experiment_id, 'b' * 64, 2, 'resume-new-runtime')
        self.assertEqual((resumed['phase'], resumed['generation']), ('proposed', 3))
        ticket = self.stop(store, experiment_id, 3, 'stop-owner-experiment')
        self.assertEqual(
            (ticket['phase'], ticket['generation'], ticket['stop_kind']),
            ('stopping', 4, 'cancelled'),
        )
        # Replaying the original create returns the old row and never resets current state.
        self.assertEqual(self.create(), made)
        self.assertEqual(store.get(self.owner, experiment_id)['phase'], 'stopping')
        with self.assertRaises(IM.ConflictError):
            self.resume(store, experiment_id, 'c' * 64, 4, 'cannot-resume-stopping')

    def test_a_revoked_context_blocks_resume_but_the_owner_can_still_stop(self):
        made = self.create()
        store = self.records()
        experiment_id = made['experiment_id']
        self.block(store, experiment_id, 1, 'block-before-revoke', blocker('candidate_unavailable'))
        self.f.host.revoke(
            self.owner, experiment_id, expected_generation=1, event_key='revoke-experiment-source'
        )
        with self.assertRaises(PermissionError):
            self.resume(store, experiment_id, 'b' * 64, 2, 'no-resume-revoked-source')
        ticket = self.stop(
            store,
            experiment_id,
            2,
            'stop-revoked-experiment',
            kind='stale',
            reason='source_changed',
        )
        self.assertEqual(ticket['phase'], 'stopping')

    def test_sql_guards_definition_history_and_direct_terminal_jumps(self):
        made = self.create()
        forbidden_updates = (
            "definition_hash='changed',generation=generation+1",
            "phase='completed',generation=generation+1",
            'generation=generation+2',
        )
        for assignment in forbidden_updates:
            with self.subTest(assignment=assignment), self.store._Tx(self.store) as conn:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute('UPDATE improvement_experiments SET ' + assignment)
        with self.store._Tx(self.store) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('DELETE FROM improvement_experiments')
        self.assertEqual(self.records().get(self.owner, made['experiment_id']), made)

    def test_on_the_old_schema_changes_are_unavailable_and_nothing_migrates(self):
        store = self.records()
        with self.assertRaises(PermissionError):
            self.block(store, EXPERIMENT, 1, 'old-schema-block')
        with self.assertRaises(PermissionError):
            self.stop(store, EXPERIMENT, 1, 'old-schema-stop')
        self.assert_untouched_schema4()

    def test_racing_compare_and_set_has_one_winner_and_no_failed_event(self):
        made = self.create()
        both_ready = threading.Barrier(2)

        def try_block(index):
            both_ready.wait()
            try:
                return self.block(
                    self.records(),
                    made['experiment_id'],
                    1,
                    f'concurrent-block-{index}',
                    blocker(fingerprint=str(index) * 64),
                )
            except IM.ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(try_block, (1, 2)))
        winners = [outcome for outcome in outcomes if outcome is not None]
        self.assertEqual(len(winners), 1)
        with closing(self.store._conn()) as conn:
            block_events = conn.execute(
                "SELECT COUNT(*) FROM improvement_events WHERE operation='experiment_block'"
            ).fetchone()[0]
            self.assertEqual(block_events, 1)
        current = self.records().get(self.owner, made['experiment_id'])
        self.assertEqual(current['generation'], 2)

    def test_policy_off_stops_new_work_but_allows_stop_and_old_replays(self):
        made = self.create()
        store = self.records()
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-after-experiment'
        )
        self.assertEqual(self.create(), made)
        with self.assertRaises(PermissionError):
            self.create('new-create-after-off')
        stopped = self.stop(
            store, made['experiment_id'], 1, 'stop-after-policy-off', reason='policy_changed'
        )
        self.assertEqual(stopped['phase'], 'stopping')

    def test_a_malformed_definition_is_refused_before_any_migration(self):
        spec = self.definition()
        malformed = (
            {'context_generation': True},
            {'base_hash': 'bad'},
            {'evidence_class': 'accepted_business'},
            {'caller_authority': 'trusted'},
            {'repeat_policy': {'kind': 'pilot', 'repeats': 1}},
        )
        for changes in malformed:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.records().create(
                    self.owner,
                    {**spec, **changes},
                    expected_context_generation=1,
                    event_key='malformed-definition',
                )
        self.assert_untouched_schema4()

    def test_sql_null_cannot_omit_stop_intent(self):
        self.create()
        with self.store._Tx(self.store) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE improvement_experiments SET phase='stopping',generation=generation+1,"
                    "stop_kind=NULL,stop_event_key='missing-stop-intent',stop_reason='owner_requested'"
                )

    def test_sql_null_cannot_omit_selected_candidate(self):
        made = self.create()
        values = (
            made['experiment_id'],
            self.owner.brain_id,
            made['definition_hash'],
            '[]',
            'owner-experiment-create',
        )
        with self.store._Tx(self.store) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    'INSERT INTO improvement_experiment_selections '
                    "VALUES(?,?,'candidate',NULL,?,?,?,0)",
                    values,
                )

    def test_an_existing_case_set_not_tied_to_the_experiment_grants_nothing(self):
        loose_cases = [dict(case, evaluator_refs=[]) for case in self.h.f.cases]
        loose = self.f.cases.put_case_set(
            self.owner, loose_cases, 49, event_key='unassociated-experiment-cases'
        )
        with self.assertRaises(PermissionError):
            self.create(case_set_id=loose['case_set_id'], case_set_hash=loose['manifest_hash'])
        self.assertEqual(self.records().list(self.owner)['items'], [])

    def test_blocked_and_stopping_rows_still_hold_the_one_slot_per_brain(self):
        made = self.create()
        store = self.records()
        # The SQL capacity fence is tested here directly, apart from the Plans live preflight.
        with closing(self.store._conn()) as conn:
            other_context = conn.execute(
                'SELECT * FROM improvement_trial_contexts WHERE id=?',
                (self.f.binding['context_id'],),
            ).fetchone()
        rival = dict(
            self.definition(),
            experiment_id=other_context['experiment_id'],
            context_id=other_context['id'],
            baseline_context_hash=other_context['context_hash'],
        )
        rival.update({key: other_context[key] for key in BINDING_KEYS})
        rival_row = (
            rival['experiment_id'],
            self.owner.brain_id,
            rival['context_id'],
            rival['target_id'],
            IM._hash(rival),
            IM._json(rival),
        )
        insert_sql = (
            'INSERT INTO improvement_experiments(id,brain_id,context_id,target_id,'
            'definition_hash,definition_json,phase,generation,created_at,updated_at) '
            "VALUES(?,?,?,?,?,?,'proposed',1,0,0)"
        )

        def insert_must_collide():
            with self.store._Tx(self.store) as conn:
                with self.assertRaisesRegex(
                    sqlite3.IntegrityError,
                    'UNIQUE constraint failed: improvement_experiments.brain_id',
                ):
                    conn.execute(insert_sql, rival_row)

        self.block(store, made['experiment_id'], 1, 'block-retains-brain-slot')
        insert_must_collide()
        self.stop(store, made['experiment_id'], 2, 'stopping-retains-brain-slot')
        insert_must_collide()


if __name__ == '__main__':
    unittest.main()
