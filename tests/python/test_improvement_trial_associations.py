"""Owner case-set imports bound, once and for good, to one trial context and one contract.

The tests drive the real encrypted Host and CaseStore with made-up owner files. An import must
commit atomically, never leak the private answers, and refuse to be rebound later.

Other test modules reuse `AssociationTests` as a fixture: keep the attribute names set in setUp
(f, owner, host, store, refs, binding, contract, saved, cases, service) and the `create` and
`count` helpers stable.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

SANDBOX = Path(tempfile.mkdtemp(prefix='as-'))
SANDBOX_LAYOUT = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAIN_PATH', 'brain'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for env_name, child in SANDBOX_LAYOUT:
    os.environ[env_name] = str(SANDBOX / child)

import test_improvement_host_snapshots as fixtures
import improvement_cases as IC
import improvement_store as IM
from improvement_evaluation import EVALUATOR_PIN
from improvement_trial_file_sources import BrainFileFixtures

if importlib.util.find_spec('improvement_trial_associations'):
    import improvement_trial_associations as A
else:
    A = None

EXPERIMENT = 'association-experiment'
DEFAULT_SEED = 47
SPLITS = ('tuning', 'qualification', 'regression')
CASE_SET_EVENT = 'owner_trial_case_set'
# Nothing that runs a trial or exposes a case may appear just because cases were imported.
DOWNSTREAM_TABLES = (
    'improvement_case_exposures',
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_trials',
    'agent_calls',
    'goals',
)
CASE_ROW_TABLES = (
    'improvement_case_sets',
    'improvement_cases',
    'improvement_case_sources',
    'improvement_case_families',
)


def acceptance_contract():
    """A two-criterion contract: a JSON shape check plus an owner-confirmed content check."""
    shape = {
        'id': 'shape',
        'category': 'mandatory',
        'critical': True,
        'kind': 'json_keys',
        'description': 'Return a JSON object with value.',
        'config': {'path': 'answer.json', 'keys': ['value']},
    }
    content = {
        'id': 'content',
        'category': 'business',
        'critical': True,
        'kind': 'owner_confirm',
        'description': 'Owner confirms the exact value is accurate.',
        'config': {'path': 'answer.json'},
    }
    return {
        'version': 1,
        'objective': 'Return the authorized source accurately.',
        'output': {'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        'criteria': [shape, content],
        'primary_metric': {
            'criterion_id': 'content',
            'direction': 'higher',
            'aggregation': 'all_pass',
        },
        'evaluator': dict(EVALUATOR_PIN),
        'unknown_conditions': ['missing_artifact', 'config_unknown'],
        'output_hash_policy': 'raw_sha256',
    }


def owner_case(number, snapshot_id, split):
    return {
        'id': f'case-{number}',
        'family_key': f'family-{number}',
        'split': split,
        'task': 'Report the selected private fixture.',
        'snapshot_ids': [snapshot_id],
        'answer': {'expected': f'private-owner-answer-{number}'},
    }


class AssociationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(A, 'Immutable scoped owner case-set association is not implemented')
        self.f = fixtures.HostSnapshotTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.owner = self.f.owner
        self.host = self.f.host
        self.store = self.f.database

        self.refs = [self.f.ref] + [self.write_extra_source(number) for number in (2, 3)]
        self.host.fixture_observer = BrainFileFixtures({ref: self.f.metadata for ref in self.refs})
        self.binding = self.open_context(EXPERIMENT, 'association-host-context')
        self.snapshots = [
            self.host.capture_snapshot(
                self.owner, EXPERIMENT, ref, event_key=f'association-snapshot-{number}'
            )
            for number, ref in enumerate(self.refs)
        ]

        self.contract = acceptance_contract()
        self.saved = self.store_contract(self.contract, 'association-contract')
        self.cases = [
            owner_case(number, snapshot['snapshot_id'], split)
            for number, (snapshot, split) in enumerate(zip(self.snapshots, SPLITS))
        ]
        self.service = A.TrialCaseAssociations(self.host)

    # -- fixture helpers (create and count are used by other modules) -------------------

    def write_extra_source(self, number):
        source = self.f.path.with_name(f'source-{number}.txt')
        source.write_bytes(f'Private association fixture {number}\r\n'.encode())
        return 'brain-file:reports/' + source.name

    def open_context(self, experiment, key):
        return self.host.create(
            self.owner,
            experiment,
            self.f.surface,
            [self.f.target['target_id']],
            source_refs=self.refs,
            event_key=key,
        )

    def store_contract(self, contract, key):
        return self.f.cases.put_contract(self.owner, contract, event_key=key)

    def create(
        self,
        *,
        event_key='create-owner-association',
        contract_id=None,
        cases=None,
        seed=DEFAULT_SEED,
    ):
        return self.service.create(
            self.owner,
            EXPERIMENT,
            contract_id or self.saved['contract_id'],
            self.cases if cases is None else cases,
            seed,
            event_key=event_key,
        )

    def count(self, table):
        return self.f.count(table)

    def cases_with(self, index, **fields):
        edited = copy.deepcopy(self.cases)
        edited[index].update(fields)
        return edited

    def stored_case_rows(self, case_set_id=None):
        sql = 'SELECT case_json FROM improvement_cases'
        args = ()
        if case_set_id is not None:
            sql += ' WHERE case_set_id=?'
            args = (case_set_id,)
        with closing(self.store._conn()) as conn:
            return [json.loads(row[0]) for row in conn.execute(sql, args)]

    def revoke_context(self, key):
        self.host.revoke(self.owner, EXPERIMENT, expected_generation=1, event_key=key)

    def assert_no_case_sets(self):
        self.assertEqual(self.count('improvement_case_sets'), 0)

    # -- tests ---------------------------------------------------------------------------

    def test_import_commits_a_bound_case_set_and_keeps_answers_private(self):
        made = self.create()
        self.assertEqual(made['context_id'], self.binding['context_id'])
        self.assertEqual(made['contract_id'], self.saved['contract_id'])
        self.assertEqual(made['contract_hash'], self.saved['manifest_hash'])
        self.assertEqual(made['counts'], {'tuning': 1, 'qualification': 1, 'regression': 1})
        self.assertEqual(self.service.get(self.owner, made['case_set_id']), made)

        case_rows = self.stored_case_rows()
        self.assertEqual([row['evaluator_refs'] for row in case_rows], [[], [], []])
        with closing(self.store._conn()) as conn:
            event_text = str(conn.execute('SELECT result_json FROM improvement_events').fetchall())
        self.assertNotIn('private-owner-answer', json.dumps(made) + event_text)
        for table in DOWNSTREAM_TABLES:
            self.assertEqual(self.count(table), 0)

    def test_replaying_the_same_event_needs_no_recapture_and_no_answer_read(self):
        made = self.create()
        events_before = self.count('improvement_events')
        self.revoke_context('revoke-associated-context')
        no_recapture = patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('Historical replay cannot recapture'),
        )
        no_answer_read = patch.object(
            IC.CaseStore, 'evaluator_case', side_effect=AssertionError('No private answer read')
        )
        with no_recapture, no_answer_read:
            self.assertEqual(self.create(), made)
        self.assertEqual(self.count('improvement_events'), events_before + 1)

    def test_a_preexisting_plain_case_set_is_never_adopted(self):
        legacy = self.f.cases.put_case_set(
            self.owner,
            [case | {'evaluator_refs': []} for case in self.cases],
            DEFAULT_SEED,
            event_key='legacy-component-case-set',
        )
        with self.assertRaisesRegex(PermissionError, 'unassociated'):
            self.create()
        with self.assertRaisesRegex(PermissionError, 'unassociated'):
            self.service.get(self.owner, legacy['case_set_id'])
        self.assertEqual(self.count('improvement_case_sets'), 1)

    def test_bound_case_set_refuses_a_second_contract(self):
        made = self.create()
        other_contract = copy.deepcopy(self.contract)
        other_contract['objective'] = 'Different owner acceptance objective.'
        other = self.store_contract(other_contract, 'other-association-contract')
        with self.assertRaisesRegex(IM.ConflictError, 'association_conflict'):
            self.create(contract_id=other['contract_id'], event_key='rebind-case-set-contract')
        self.assertEqual(self.service.get(self.owner, made['case_set_id']), made)

    def test_bound_case_set_refuses_a_second_context(self):
        made = self.create()
        self.open_context('other-association-context', 'other-association-context')
        with self.assertRaisesRegex(IM.ConflictError, 'association_conflict'):
            self.service.create(
                self.owner,
                'other-association-context',
                self.saved['contract_id'],
                self.cases,
                DEFAULT_SEED,
                event_key='rebind-case-set-context',
            )
        self.assertEqual(self.service.get(self.owner, made['case_set_id']), made)

    def test_reusing_an_event_key_with_new_payload_is_a_conflict(self):
        made = self.create()
        with self.assertRaisesRegex(IM.ConflictError, 'event_payload_conflict'):
            self.create(seed=48)
        new_answer = self.cases_with(1, answer={'expected': 'another private answer'})
        with self.assertRaisesRegex(IM.ConflictError, 'event_payload_conflict'):
            self.create(cases=new_answer)
        self.assertEqual(self.service.get(self.owner, made['case_set_id']), made)
        self.assertEqual(self.count('improvement_case_sets'), 1)

    def test_owner_json_may_not_supply_evaluator_refs(self):
        with self.assertRaises(ValueError):
            self.create(cases=self.cases_with(0, evaluator_refs=['attacker-checker']))
        self.assert_no_case_sets()

    def test_new_event_for_same_import_reuses_rows_without_touching_answers(self):
        made = self.create()
        answer_hashes = {IM._hash(case['answer']) for case in self.cases}
        blobs = self.f.blobs
        forbidden = {
            'solver_case': 'No solver exposure',
            'evaluator_case': 'No private evaluator projection',
            'improver_cases': 'No qualification exposure',
        }
        with ExitStack() as stack:
            reads = stack.enter_context(patch.object(blobs, 'read', wraps=blobs.read))
            for name, message in forbidden.items():
                stack.enter_context(
                    patch.object(IC.CaseStore, name, side_effect=AssertionError(message))
                )
            self.assertEqual(self.create(event_key='same-association-different-event'), made)
        read_hashes = {call.args[1] for call in reads.call_args_list}
        self.assertFalse(answer_hashes & read_hashes)
        self.assertEqual(self.count('improvement_case_sets'), 1)
        self.assertEqual(self.count('improvement_case_exposures'), 0)
        self.assertEqual(self.count('improvement_qualification'), 0)

    def test_failed_import_event_undoes_every_case_row(self):
        real_event = self.f.assets._event

        def event_or_fail(conn, principal, key, operation, payload, result):
            if operation == CASE_SET_EVENT:
                raise OSError('synthetic association event failure')
            return real_event(conn, principal, key, operation, payload, result)

        events_before = self.count('improvement_events')
        with (
            patch.object(self.f.assets, '_event', side_effect=event_or_fail),
            self.assertRaises(OSError),
        ):
            self.create()
        for table in CASE_ROW_TABLES:
            self.assertEqual(self.count(table), 0)
        self.assertEqual(self.count('improvement_events'), events_before)
        # With the failure gone the same import goes through.
        self.assertEqual(self.create()['counts']['qualification'], 1)

    def test_snapshot_under_another_grant_aborts_the_whole_import(self):
        second = self.f.cases.get_snapshot(self.owner, self.snapshots[1]['snapshot_id'])
        raw = self.f.blobs.read(self.owner.brain_id, second['source_hash'])
        foreign_manifest = second['manifest'] | {'grant_hash': self.f.binding['grant_hash']}
        regranted = self.f.cases.put_snapshot(
            self.owner,
            foreign_manifest,
            raw,
            raw,
            event_key='different-grant-qualification-snapshot',
        )
        mixed = self.cases_with(1, snapshot_ids=[regranted['snapshot_id']])
        events_before = self.count('improvement_events')
        with self.assertRaisesRegex(PermissionError, 'grant_mismatch'):
            self.create(cases=mixed)
        self.assert_no_case_sets()
        self.assertEqual(self.count('improvement_events'), events_before)
        self.assertEqual(self.count('improvement_qualification'), 0)

    def test_checker_refs_come_from_the_host_registry_and_are_never_run_on_import(self):
        checker_hash = 'a' * 64
        checked_contract = copy.deepcopy(self.contract)
        checked_contract['criteria'][1].update(
            kind='host_checker',
            config={'checker_id': 'trusted-checker', 'version': 'v1', 'hash': checker_hash},
        )
        saved = self.store_contract(checked_contract, 'trusted-checker-contract')

        # Without a registry entry the checker simply does not exist.
        with self.assertRaisesRegex(PermissionError, 'checker_unavailable'):
            self.create(contract_id=saved['contract_id'])

        registered = {
            'version': 'v1',
            'hash': checker_hash,
            'check': lambda *args: self.fail('No checker execution during import'),
        }

        def import_with(entry, key):
            service = A.TrialCaseAssociations(
                self.host, checker_registry={'trusted-checker': entry}
            )
            return service.create(
                self.owner,
                EXPERIMENT,
                saved['contract_id'],
                self.cases,
                DEFAULT_SEED,
                event_key=key,
            )

        # Any drift from the pinned entry, or an extra caller field, is refused.
        for drift in (
            {'version': 'v2'},
            {'hash': 'b' * 64},
            {'check': None},
            {'extra': 'caller field'},
        ):
            with self.assertRaisesRegex(PermissionError, 'checker_unavailable'):
                import_with(registered | drift, 'wrong-checker-import')

        made = import_with(registered, 'trusted-checker-import')
        rows = self.stored_case_rows(made['case_set_id'])
        self.assertEqual([row['evaluator_refs'] for row in rows], [['trusted-checker']] * 3)

    def test_outdated_evaluator_pin_cannot_back_an_import(self):
        stale_contract = copy.deepcopy(self.contract)
        stale_contract['evaluator']['hash'] = 'f' * 64
        saved = self.store_contract(stale_contract, 'historical-contract-pin')
        with self.assertRaisesRegex(PermissionError, 'evaluator_unavailable'):
            self.create(contract_id=saved['contract_id'])
        self.assert_no_case_sets()

    def test_wrong_brain_missing_contract_or_malformed_request_writes_nothing(self):
        with self.assertRaises(PermissionError):
            self.service.create(
                self.f.other,
                EXPERIMENT,
                self.saved['contract_id'],
                self.cases,
                DEFAULT_SEED,
                event_key='foreign-association-create',
            )
        with self.assertRaises(PermissionError):
            self.create(contract_id='missing-contract')
        with self.assertRaises(ValueError):
            self.create(seed=True)
        with self.assertRaises(ValueError):
            self.create(cases=self.cases_with(2, authority='complete'))
        self.assert_no_case_sets()

    def test_revoked_context_refuses_new_imports(self):
        self.revoke_context('revoke-before-import')
        with self.assertRaisesRegex(PermissionError, 'revoked'):
            self.create()
        self.assert_no_case_sets()

    def test_revocation_landing_mid_import_leaves_no_orphan_rows(self):
        real_observe = self.host._snapshot_observe

        def observe_then_revoke(principal, binding):
            real_observe(principal, binding)
            self.revoke_context('revoke-during-import')

        with (
            patch.object(self.host, '_snapshot_observe', side_effect=observe_then_revoke),
            self.assertRaisesRegex(PermissionError, 'revoked'),
        ):
            self.create()
        self.assert_no_case_sets()

    def test_policy_switched_off_refuses_new_imports(self):
        self.f.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-before-import'
        )
        with self.assertRaises(PermissionError):
            self.create()
        self.assert_no_case_sets()

    def test_source_edited_while_answers_are_encrypted_aborts_the_import(self):
        real_write = self.f.blobs.write

        def write_then_edit_source(brain, raw):
            stored = real_write(brain, raw)
            if b'private-owner-answer' in raw:
                self.f.path.write_bytes(b'owner edited source while import was being encrypted')
            return stored

        events_before = self.count('improvement_events')
        with (
            patch.object(self.f.blobs, 'write', side_effect=write_then_edit_source),
            self.assertRaises(IM.ConflictError),
        ):
            self.create()
        self.assert_no_case_sets()
        self.assertEqual(self.count('improvement_events'), events_before)

    def test_two_simultaneous_identical_imports_produce_one_case_set(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda _: self.create(), range(2))
        self.assertEqual(first, second)
        self.assertEqual(self.count('improvement_case_sets'), 1)
        with closing(self.store._conn()) as conn:
            event_rows = conn.execute(
                f"SELECT COUNT(*) FROM improvement_events WHERE operation='{CASE_SET_EVENT}'"
            ).fetchone()[0]
            self.assertEqual(event_rows, 1)
            # The event log is append-only, so its row cannot be removed either.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(f"DELETE FROM improvement_events WHERE operation='{CASE_SET_EVENT}'")

    def test_metadata_reads_stay_cold_and_never_reach_live_sources(self):
        from resonance_store import GoalStore

        # A brand-new database: reading must refuse without creating the schema.
        cold = GoalStore(self.f.root / 'cold-associations.sqlite3')
        with self.assertRaisesRegex(PermissionError, 'unassociated'):
            A.read_association(
                IM.ImprovementStore(cold, self.f.blobs), self.owner, 'missing-case-set'
            )
        self.assertEqual(IM._schema_version(cold), 0)

        made = self.create()
        readonly_assets = IM.read_existing(self.store.path, self.f.blobs)
        no_live_read = patch.object(
            self.host,
            '_snapshot_observe',
            side_effect=AssertionError('Metadata cannot read live sources'),
        )
        no_answers = patch.object(
            IC.CaseStore, 'evaluator_case', side_effect=AssertionError('No private answers')
        )
        with no_live_read, no_answers:
            read_back = A.read_association(readonly_assets, self.owner, made['case_set_id'])
            self.assertEqual(read_back, made)
        with self.assertRaises(PermissionError):
            A.read_association(readonly_assets, self.f.other, made['case_set_id'])


if __name__ == '__main__':
    unittest.main()
