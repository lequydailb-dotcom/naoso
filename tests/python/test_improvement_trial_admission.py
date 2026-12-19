"""Owner trial admission end to end: native availability is faked, no real query is sent.

Other suites reuse ``AdmissionTests`` as a fixture, so its setUp attributes and helper
methods keep their names.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import test_improvement_trial_associations as fixtures
import improvement_store as IM
from improvement_assets import capture_source
from improvement_claude import ClaudeTrialAdapter
from agent_ledger import CallLedger

if importlib.util.find_spec('improvement_trial_admission'):
    import improvement_trial_admission as A
else:
    A = None

# Tables that one admission writes; a refused admission must leave all of them empty.
ADMISSION_TABLES = (
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_trials',
    'agent_calls',
)
# Each of these events is written inside the admission transaction, so a failure at any
# one of them has to roll the whole admission back.
ADMISSION_EVENT_OPERATIONS = (
    'qualification_reserve',
    'trial_reserve',
    'trial_owner_plan',
    'trial_owner_start',
)


def forbid_native_probe(reason):
    """Patch the native availability check so that reaching it fails the test."""
    return patch.object(ClaudeTrialAdapter, 'verify', side_effect=AssertionError(reason))


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(A, 'Atomic owner trial admission is missing')
        self.f = fixtures.AssociationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.owner = self.f.owner
        self.host = self.f.host
        self.assets = self.f.f.assets
        self.store = self.f.store
        case_link = self.f.create()
        shared_bundle = self.assets.create_bundle(
            self.owner, [self.f.f.target['revision_id']], event_key='admission-base-bundle'
        )
        self.public = {
            'event_key': 'owner-admit-case-1',
            'experiment_id': 'association-experiment',
            'contract_id': self.f.saved['contract_id'],
            'case_set_id': case_link['case_set_id'],
            'case_id': 'case-1',
            'base_bundle_id': shared_bundle['bundle_id'],
            'candidate_bundle_id': shared_bundle['bundle_id'],
            'variant': 'baseline',
            'repeat': 1,
            'timeout_seconds': 120,
            'expected_context_generation': 1,
        }
        self.admission = A.TrialAdmission(self.host)
        self.verified = {'supported': True, 'reason': None, 'capability_hash': 'c' * 64}
        self.verify_patch = patch.object(ClaudeTrialAdapter, 'verify', return_value=self.verified)
        self.verify = self.verify_patch.start()
        self.addCleanup(self.verify_patch.stop)

    # Fixture API used by other suites.

    def admit(self, **changes):
        return self.admission.admit(self.owner, {**self.public, **changes})

    def count(self, table):
        return self.f.count(table)

    def assert_no_admission(self):
        for table in ADMISSION_TABLES:
            self.assertEqual(self.count(table), 0, table)
        self.assertEqual(self._owner_event_total(), 0)

    # Local helpers.

    def _owner_event_total(self):
        with closing(self.store._conn()) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM improvement_events WHERE operation IN ('trial_owner_plan','trial_owner_start')"
            ).fetchone()[0]

    def _event_results(self, operation):
        with closing(self.store._conn()) as conn:
            rows = conn.execute(
                'SELECT result_json FROM improvement_events WHERE operation=?', (operation,)
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def _capture_bundle(self, source, raw, capture_key, bundle_key, **capture_options):
        captured = self.assets.capture(
            self.owner, source, raw, event_key=capture_key, **capture_options
        )
        bundle = self.assets.create_bundle(
            self.owner, [captured['revision_id']], event_key=bundle_key
        )
        return captured, bundle

    def _capture_skill(self, slug):
        return capture_source(self.f.f.brain, 'skill', slug, pack_state_dir=self.f.f.root / 'packs')

    # Successful admission.

    def test_admission_reserves_qualification_trial_and_call_without_reading_answers(self):
        private_answers = {IM._hash(case['answer']) for case in self.f.cases}
        with patch.object(self.f.f.blobs, 'read', wraps=self.f.f.blobs.read) as blob_reads:
            admitted = self.admit()
        self.assertIsInstance(admitted, A.AdmittedTrial)
        stored = self.admission.trials.get(self.owner, admitted.trial_id)
        pins = admitted.request['pins']
        self.assertEqual(stored['request'], admitted.request)
        self.assertEqual(
            (stored['status'], stored['generation'], stored['attempt']), ('reserved', 1, 1)
        )
        self.assertEqual(pins['contract_hash'], self.f.saved['manifest_hash'])
        self.assertEqual(pins['grant_hash'], self.f.binding['grant_hash'])
        self.assertEqual(pins['engine_config_hash'], IM._hash(self.f.f.engine))
        self.assertEqual(
            admitted.request['baseline_context_hash'], self.f.binding['baseline_context_hash']
        )
        self.assertEqual(self.count('improvement_qualification'), 1)
        self.assertEqual(self.count('agent_calls'), 1)
        self.assertEqual(self.count('improvement_case_exposures'), 0)
        read_digests = {call.args[1] for call in blob_reads.call_args_list}
        self.assertFalse(private_answers & read_digests)
        with closing(self.store._conn()) as conn:
            qualification_status = conn.execute(
                'SELECT status FROM improvement_qualification'
            ).fetchone()[0]
            self.assertEqual(qualification_status, 'reserved')
            self.assertEqual(conn.execute('SELECT engine_at FROM agent_calls').fetchone()[0], None)
        start_events = self._event_results('trial_owner_start')
        self.assertEqual(set(start_events[0]), {'trial_id', 'reserve_event_key', 'plan_hash'})
        self.assertNotIn('private-owner-answer', json.dumps(start_events))
        rereserved = self.admission.trials.reserve(
            self.owner, admitted.request, event_key=admitted.reserve_event_key
        )
        self.assertEqual(rereserved['trial_id'], admitted.trial_id)

    def test_native_check_finishes_before_the_write_transaction_opens(self):
        probe_done = [False]
        real_transaction = self.store._Tx

        def guarded_transaction(store):
            self.assertTrue(
                probe_done[0], 'Native preflight must finish before the writer transaction opens'
            )
            return real_transaction(store)

        def probe_with_nothing_reserved(adapter):
            self.assert_no_admission()
            probe_done[0] = True
            return self.verified

        with (
            patch.object(ClaudeTrialAdapter, 'verify', probe_with_nothing_reserved),
            patch.object(self.store, '_Tx', guarded_transaction),
        ):
            self.admit()

    def test_deadline_counts_from_the_end_of_the_native_probe(self):
        now = [1000.0]

        def slow_probe(adapter):
            now[0] = 2000.0
            return self.verified

        with (
            patch.object(A.time, 'time', side_effect=lambda: now[0]),
            patch.object(ClaudeTrialAdapter, 'verify', slow_probe),
        ):
            admitted = self.admit()
        self.assertEqual(admitted.request['deadline_at'], 2120.0)

    def test_stored_plan_keeps_timeout_policy_and_pins(self):
        admitted = self.admit()
        plan_event = self._event_results('trial_owner_plan')[0]
        self.assertIsNotNone(
            plan_event.get('plan'),
            'A hash-only event cannot preserve the actual timeout and association plan',
        )
        plan = plan_event['plan']
        self.assertEqual(plan['timeout_seconds'], 120)
        self.assertEqual(plan['pins'], admitted.request['pins'])
        self.assertEqual(plan['case_set_id'], self.public['case_set_id'])
        self.assertEqual(plan['base_bundle_id'], self.public['base_bundle_id'])
        self.assertEqual(plan['timeout_policy']['version'], 1)
        self.assertEqual(plan_event['plan_hash'], IM._hash(plan))

    # Replays of the same event key.

    def test_replay_hands_back_an_unmodified_copy_of_the_request(self):
        admitted = self.admit()
        pristine = copy.deepcopy(admitted.request)
        admitted.request['deadline_at'] = 1
        admitted.request['pins']['grant_hash'] = '0' * 64
        self.assertEqual(self.admit().request, pristine)

    def test_replay_after_revocation_skips_every_probe_and_keeps_the_deadline(self):
        admitted = self.admit()
        self.host.revoke(
            self.owner,
            self.public['experiment_id'],
            expected_generation=1,
            event_key='revoke-after-admit',
        )
        with (
            forbid_native_probe('Replay cannot probe native'),
            patch.object(
                self.host, 'live_guard', side_effect=AssertionError('Replay cannot observe sources')
            ),
            patch.object(A.time, 'time', return_value=time.time() + 10000),
        ):
            replayed = self.admit()
        self.assertEqual(replayed, admitted)
        self.assertEqual(self.count('agent_calls'), 1)

    def test_replay_of_a_cancelled_trial_does_not_reopen_it(self):
        admitted = self.admit()
        self.admission.trials.cancel(
            self.owner, admitted.trial_id, expected_generation=1, event_key='admission-cancel-slot'
        )
        with forbid_native_probe('No query retry'):
            self.assertEqual(self.admit(), admitted)
        current = self.admission.trials.get(self.owner, admitted.trial_id)
        self.assertEqual(current['status'], 'cancelled')
        self.assertEqual(self.count('agent_calls'), 1)

    # Conflicts with an earlier admission are caught before the native check.

    def test_changed_payload_or_taken_slot_conflicts_before_native_probe(self):
        self.admit()
        with forbid_native_probe('Conflict must precede native'):
            with self.assertRaises(IM.ConflictError):
                self.admit(timeout_seconds=121)
            with self.assertRaises(IM.ConflictError):
                self.admit(event_key='different-key-same-slot')
        self.assertEqual(self.count('agent_calls'), 1)

    def test_experiment_plan_locks_the_timeout(self):
        self.admit()
        with forbid_native_probe('Plan conflict precedes probe'):
            with self.assertRaises(IM.ConflictError):
                self.admit(
                    event_key='different-slot-new-timeout', case_id='case-2', timeout_seconds=121
                )
        self.assertEqual(self.count('agent_calls'), 1)

    def test_experiment_plan_locks_the_case_set(self):
        self.admit()
        second_link = self.f.create(seed=48, event_key='admission-another-case-set')
        with forbid_native_probe('Plan conflict precedes native'):
            with self.assertRaises(IM.ConflictError):
                self.admit(event_key='other-slot-case-set', case_set_id=second_link['case_set_id'])
        self.assertEqual(self.count('agent_calls'), 1)

    def test_further_slots_reuse_qualification_and_plan(self):
        baseline = self.admit()
        candidate = self.admit(event_key='owner-admit-candidate', variant='candidate')
        tuning = self.admit(event_key='owner-admit-tuning', case_id='case-0')
        self.assertNotEqual(baseline.trial_id, candidate.trial_id)
        self.assertEqual(
            baseline.request['qualification_id'], candidate.request['qualification_id']
        )
        self.assertNotIn('qualification_id', tuning.request)
        self.assertEqual(self.count('improvement_qualification'), 1)
        self.assertEqual(self.count('agent_calls'), 3)
        self.assertEqual(len(self._event_results('trial_owner_plan')), 1)

    # Native availability problems.

    def test_unsupported_or_malformed_capability_reserves_nothing(self):
        bad_answers = (
            {'supported': False, 'reason': 'unavailable'},
            {'supported': True},
            {'supported': 1, 'capability_hash': 'c' * 64},
        )
        for answer in bad_answers:
            with (
                self.subTest(result=answer),
                patch.object(ClaudeTrialAdapter, 'verify', return_value=answer),
            ):
                with self.assertRaises((ValueError, PermissionError)):
                    self.admit()
                self.assert_no_admission()

    def test_native_error_or_source_edit_during_check_leaves_nothing(self):
        broken_probe = patch.object(
            ClaudeTrialAdapter, 'verify', side_effect=OSError('synthetic unavailable native')
        )
        with broken_probe:
            with self.assertRaises((ValueError, PermissionError)):
                self.admit()
        self.assert_no_admission()

        def probe_that_edits_source(adapter):
            self.f.f.protected.write_bytes(
                b'Owner changed protected instructions during availability probe.'
            )
            return self.verified

        with (
            patch.object(ClaudeTrialAdapter, 'verify', probe_that_edits_source),
            self.assertRaises((IM.ConflictError, ValueError)),
        ):
            self.admit()
        self.assert_no_admission()

    # Bad requests are refused before the native check.

    def test_foreign_owner_stale_generation_and_injected_fields_are_refused(self):
        injected_fields = (
            {'pins': {}},
            {'qualification_id': 'forged'},
            {'deadline_at': time.time() + 300},
        )
        with forbid_native_probe('Invalid request cannot probe'):
            with self.assertRaises(PermissionError):
                self.admission.admit(self.f.f.other, self.public)
            with self.assertRaises(IM.ConflictError):
                self.admit(expected_context_generation=2)
            for injected in injected_fields:
                with self.assertRaises(ValueError):
                    self.admit(**injected)
        self.assert_no_admission()

    def test_contract_outside_the_association_is_refused(self):
        other_contract = copy.deepcopy(self.f.contract)
        other_contract['objective'] = 'Different owner contract'
        stored = self.f.f.cases.put_contract(
            self.owner, other_contract, event_key='admission-other-contract'
        )
        with forbid_native_probe('Association must precede probe'):
            with self.assertRaises((ValueError, PermissionError)):
                self.admit(contract_id=stored['contract_id'])
        self.assert_no_admission()

    def test_case_set_that_was_never_associated_is_refused(self):
        loose_cases = [{**case, 'evaluator_refs': []} for case in self.f.cases]
        loose_set = self.f.f.cases.put_case_set(
            self.owner, loose_cases, 49, event_key='unassociated-admission-case-set'
        )
        with forbid_native_probe('Association must precede native'):
            with self.assertRaisesRegex(PermissionError, 'unassociated'):
                self.admit(case_set_id=loose_set['case_set_id'])
        self.assert_no_admission()

    def test_bundle_for_a_different_target_is_refused_as_base_or_candidate(self):
        other_skill = self.f.f.brain / 'skills/other/SKILL.md'
        other_skill.parent.mkdir()
        other_skill.write_bytes(
            b'---\nname: Other\ndescription: Another skill.\n---\nDifferent owner target.\n'
        )
        source, raw = self._capture_skill('other')
        _, foreign_bundle = self._capture_bundle(
            source, raw, 'admission-another-target', 'admission-another-target-bundle'
        )
        for field in ('base_bundle_id', 'candidate_bundle_id'):
            with self.subTest(field=field), forbid_native_probe('Wrong bundle cannot probe'):
                with self.assertRaises(PermissionError):
                    self.admit(**{field: foreign_bundle['bundle_id']})
        self.assert_no_admission()

    def test_checker_swapped_during_native_check_is_not_silently_accepted(self):
        checker_contract = copy.deepcopy(self.f.contract)
        checker_contract['criteria'][1].update(
            kind='host_checker',
            config={'checker_id': 'host-approved', 'version': '1', 'hash': 'd' * 64},
        )
        stored = self.f.f.cases.put_contract(
            self.owner, checker_contract, event_key='admission-checker-contract'
        )
        registry = {
            'host-approved': {
                'version': '1',
                'hash': 'd' * 64,
                'check': lambda *args: self.fail('Admission must not run checker'),
            }
        }
        linker = fixtures.A.TrialCaseAssociations(self.host, checker_registry=registry)
        checker_link = linker.create(
            self.owner,
            self.public['experiment_id'],
            stored['contract_id'],
            self.f.cases,
            50,
            event_key='admission-checker-cases',
        )
        self.public.update(
            contract_id=stored['contract_id'], case_set_id=checker_link['case_set_id']
        )
        self.admission = A.TrialAdmission(self.host, checker_registry=registry)

        def probe_that_swaps_checker(adapter):
            registry['host-approved']['check'] = lambda *args: self.fail(
                'Replacement checker must not run'
            )
            return self.verified

        with (
            patch.object(ClaudeTrialAdapter, 'verify', probe_that_swaps_checker),
            self.assertRaises(IM.ConflictError),
        ):
            self.admit()
        self.assert_no_admission()

    def test_corrupt_target_blob_is_refused_before_native_probe(self):
        real_read = self.f.f.blobs.read
        frozen_digest = self.f.f.target['source_hash']

        def read_with_corruption(brain, digest):
            if digest == frozen_digest:
                return b'not the frozen source'
            return real_read(brain, digest)

        with (
            patch.object(self.f.f.blobs, 'read', read_with_corruption),
            forbid_native_probe('Corrupt baseline cannot probe'),
        ):
            with self.assertRaises(PermissionError):
                self.admit()
        self.assert_no_admission()

    def test_numeric_enabled_flag_is_not_a_boolean_source(self):
        source, raw = self._capture_skill('report')
        # The old capture call takes any truthy value for the dataclass field, but a JSON
        # number 1 must still not count as a valid boolean "enabled" on the source.
        _, legacy_bundle = self._capture_bundle(
            replace(source, enabled=1), raw, 'legacy-numeric-enabled', 'legacy-enabled-bundle'
        )
        with self.assertRaisesRegex(PermissionError, 'baseline_revision_unavailable'):
            self.admit(
                base_bundle_id=legacy_bundle['bundle_id'],
                candidate_bundle_id=legacy_bundle['bundle_id'],
            )
        self.assert_no_admission()

    def test_policy_turned_off_is_refused_before_native_probe(self):
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='admission-disable-policy'
        )
        with forbid_native_probe('Off policy cannot probe'):
            with self.assertRaises(PermissionError):
                self.admit()
        self.assert_no_admission()

    # Failures inside the write transaction roll everything back.

    def test_failure_at_any_admission_event_rolls_back_the_whole_admission(self):
        for operation in ADMISSION_EVENT_OPERATIONS:
            events_before = self.count('improvement_events')
            # Qualification events go through a static helper on CaseStore, so the failure is
            # injected with a SQL trigger: it fires at the same storage point whichever
            # wrapper writes the event.
            trigger_sql = (
                'CREATE TRIGGER fail_admission_event BEFORE INSERT ON improvement_events '
                "WHEN NEW.operation='"
                + operation
                + "' BEGIN SELECT RAISE(ABORT,'synthetic_admission_failure'); END"
            )
            with closing(self.store._conn()) as conn:
                conn.execute(trigger_sql)
            try:
                with self.subTest(operation=operation), self.assertRaises(sqlite3.IntegrityError):
                    self.admit()
            finally:
                with closing(self.store._conn()) as conn:
                    conn.execute('DROP TRIGGER fail_admission_event')
            self.assert_no_admission()
            self.assertEqual(self.count('improvement_events'), events_before)

    def test_full_call_ledger_rolls_back_the_qualification_claim(self):
        with (
            patch.object(CallLedger, 'reserve', return_value=None),
            self.assertRaises(IM.ConflictError),
        ):
            self.admit()
        self.assert_no_admission()

    def test_source_edit_after_trial_write_rolls_back_the_admission(self):
        real_event = self.assets._event

        def event_then_edit(c, p, key, operation, payload, result):
            written = real_event(c, p, key, operation, payload, result)
            if operation == 'trial_reserve':
                self.f.f.protected.write_bytes(b'Owner edited source during admission commit.')
            return written

        with (
            patch.object(self.assets, '_event', event_then_edit),
            self.assertRaises((IM.ConflictError, ValueError)),
        ):
            self.admit()
        self.assert_no_admission()

    def test_two_threads_with_one_event_key_get_one_trial_and_one_call(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.admit(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.count('agent_calls'), 1)
        self.assertEqual(self.count('improvement_trials'), 1)
        self.assertEqual(self.count('improvement_qualification'), 1)

    # Baseline must be current; an old candidate becomes unavailable.

    def _fresh_experiment_after_source_edit(self):
        skill_file = self.f.f.skill
        skill_file.write_bytes(skill_file.read_bytes() + b'Current owner body change.\n')
        source, raw = self._capture_skill('report')
        captured = self.assets.capture(
            self.owner, source, raw, expected_generation=1, event_key='admission-current-source'
        )
        self.host.create(
            self.owner,
            'fresh-source-experiment',
            self.f.f.surface,
            [captured['target_id']],
            source_refs=self.f.refs,
            event_key='admission-fresh-context',
        )
        snapshots = []
        for index, ref in enumerate(self.f.refs):
            snapshots.append(
                self.host.capture_snapshot(
                    self.owner,
                    'fresh-source-experiment',
                    ref,
                    event_key='admission-fresh-snapshot-' + str(index),
                )
            )
        pinned_cases = [
            {**case, 'snapshot_ids': [snapshot['snapshot_id']]}
            for case, snapshot in zip(self.f.cases, snapshots)
        ]
        fresh_link = self.f.service.create(
            self.owner,
            'fresh-source-experiment',
            self.f.saved['contract_id'],
            pinned_cases,
            48,
            event_key='admission-fresh-association',
        )
        return captured, fresh_link

    def test_stale_baseline_and_stale_candidate_are_both_unavailable(self):
        stale_bundle = self.public['base_bundle_id']
        captured, fresh_link = self._fresh_experiment_after_source_edit()
        self.public.update(
            experiment_id='fresh-source-experiment', case_set_id=fresh_link['case_set_id']
        )
        with self.assertRaisesRegex((ValueError, PermissionError), 'baseline_revision_unavailable'):
            self.admit()
        current_bundle = self.assets.create_bundle(
            self.owner, [captured['revision_id']], event_key='admission-current-bundle'
        )
        self.public['base_bundle_id'] = current_bundle['bundle_id']
        self.public['candidate_bundle_id'] = stale_bundle
        with self.assertRaisesRegex(
            (ValueError, PermissionError), 'candidate_revision_unavailable'
        ):
            self.admit()
        self.assert_no_admission()
        self.public['candidate_bundle_id'] = current_bundle['bundle_id']
        admitted = self.admit()
        self.assertEqual(
            admitted.request['pins']['base_bundle_hash'], current_bundle['manifest_hash']
        )


if __name__ == '__main__':
    unittest.main()
