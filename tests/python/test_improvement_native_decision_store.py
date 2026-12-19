"""Image decisions kept by the host in real SQLite and encrypted blobs; nothing native runs.

This file is also a fixture. Other tests use ``joined()``, ``decisions`` and ``fixture``
from here, and borrow ``setUp``, ``current``, ``persist``, ``rows`` and ``record`` from
``DecisionStoreTests``, so none of those names may change.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib
import json
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

import improvement_store as IM
import test_improvement_native_observation as grammar
import test_improvement_store as fixture
from improvement_blobs import AssetUnavailable

DECISIONS_MODULE = 'improvement_native_decisions'
BRAIN = 'brain-a'
POLICY_HASH = 'a' * 64
AUTHORITY_CHANGED = 'current_authority_changed'
SCOPE_HASH = '9' * 64


def _load_decisions():
    """The decision module, or None when it is genuinely absent (other import errors raise)."""
    try:
        return importlib.import_module(DECISIONS_MODULE)
    except ModuleNotFoundError as missing:
        if missing.name == DECISIONS_MODULE:
            return None
        raise


decisions = _load_decisions()

# Image observation fields that frame the record instead of being part of its hash.
FRAMING_FIELDS = frozenset(
    {
        'version',
        'type',
        'sequence',
        'launch_nonce',
        'worker_pid',
        'worker_birth',
        'observation_hash',
    }
)
# Values the joined record copies up from the observation body.
LIFTED_FROM_BODY = ('purpose', 'nonce', 'native_pid', 'native_birth', 'observation_hash')
WORKER_FIELDS = ('launch_nonce', 'worker_pid', 'worker_birth')
ENVELOPE_FIELDS = frozenset({'source', 'source_sequence', 'body'})


def digest_of(value, **options):
    return hashlib.sha256(grammar.canonical(value, **options)).hexdigest()


def query_dispatch():
    """A query dispatch carrying a private marker that must never reach the audit row."""
    marker = 'PRIVATE_DISPATCH_\u0111\u1ed1i_so\u00e1t\r\n'
    return {
        'version': 1,
        'purpose': 'query',
        'basis': 'native_argument_consistency',
        'argument_consistency': {'synthetic_private_marker': marker},
        'environment_hash': 'e' * 64,
        'source_policy_hash': POLICY_HASH,
    }


def joined():
    """One image observation paired with its query dispatch, shaped as the host keeps it."""
    observation = grammar.image()
    body = observation['body']
    image = {name: item for name, item in observation.items() if name not in ENVELOPE_FIELDS}
    image.update(body)
    dispatch = query_dispatch()
    record = {'version': 2}
    for name in WORKER_FIELDS:
        record[name] = image[name]
    for name in LIFTED_FROM_BODY:
        record[name] = body[name]
    record['dispatch_hash'] = digest_of(dispatch)
    record['dispatch'] = dispatch
    record['image'] = image
    return record


class DecisionStoreTests(unittest.TestCase):
    def setUp(self):
        fixture.ImprovementStoreTests.setUp(self)
        IM.ensure(self.rs)
        self.assertIsNotNone(decisions, 'durable native decision store missing')
        store_class = decisions.NativeImageDecisionStore
        self.decisions = store_class(self.store)
        self.scope = SCOPE_HASH
        # Each connection handed to the live-authority hook, in call order.
        self.calls = []

    def current(self, conn, observation):
        """Live-authority hook: say allow for as long as the policy stays at version 0."""
        self.calls.append(conn)
        policy = self.store._policy(conn, BRAIN)
        if policy['version'] != 0:
            raise IM.ConflictError(AUTHORITY_CHANGED)
        self.assertEqual(observation['dispatch']['source_policy_hash'], POLICY_HASH)
        return 'allow'

    def persist(self, value=None, **kwargs):
        hook = kwargs.pop('current', self.current)
        observation = value if value is not None else joined()
        return self.decisions.persist(
            self.owner, observation, scope_hash=self.scope, current=hook, **kwargs
        )

    def rows(self):
        with closing(self.rs._conn()) as conn:
            events = conn.execute('SELECT * FROM improvement_events')
            return [dict(event) for event in events]

    def record(self):
        first_event = self.rows()[0]
        return json.loads(first_event['result_json'])

    # --- helpers for the cases below -------------------------------------------

    def stored_plaintext(self, record):
        return b''.join(self.blobs.read(BRAIN, blob_hash) for blob_hash in record['blob_hashes'])

    def assert_nothing_written(self):
        self.assertEqual(self.rows(), [])

    def assert_authority_checks(self, expected):
        self.assertEqual(len(self.calls), expected)

    def assert_single_event(self):
        self.assertEqual(len(self.rows()), 1)

    @staticmethod
    def reseal(observation):
        """Recompute the observation hash so any remaining fault is the one under test."""
        image = observation['image']
        sealed = {name: image[name] for name in WORKER_FIELDS}
        for name, item in image.items():
            if name not in FRAMING_FIELDS:
                sealed[name] = item
        fresh_hash = digest_of(sealed, ascii=True)
        image['observation_hash'] = fresh_hash
        observation['observation_hash'] = fresh_hash

    # --- cases -------------------------------------------------------------------

    def test_record_is_encrypted_and_the_audit_row_keeps_only_hashes(self):
        observation = joined()
        outcome = self.persist(observation)
        self.assertEqual(set(outcome), {'decision', 'durable_evidence_hash'})
        self.assertEqual(outcome['decision'], 'allow')
        audit = self.record()
        self.assertEqual(outcome['durable_evidence_hash'], IM._hash(audit))

        # Only the encrypted blobs hold the full observation; the audit row does not.
        plaintext = self.stored_plaintext(audit)
        self.assertEqual(json.loads(plaintext), observation)
        self.assertEqual(hashlib.sha256(plaintext).hexdigest(), audit['joined_hash'])
        self.assertNotIn('PRIVATE_DISPATCH', self.rows()[0]['result_json'])
        encrypted_files = list(self.root.joinpath('assets').rglob('*.enc'))
        self.assertTrue(encrypted_files)
        self.assertTrue(all(path.read_text('ascii').startswith('enc:') for path in encrypted_files))
        self.assert_authority_checks(2)

    def test_exact_replay_asks_authority_again_and_writes_no_second_signal(self):
        original = self.persist()
        self.assertEqual(self.persist(), original)
        self.assert_single_event()
        # Each persist consults the live authority twice, the replay included.
        self.assert_authority_checks(4)
        self.store.set_policy(self.owner, 'off', expected_version=0, event_key='policy-change-1')
        with self.assertRaisesRegex(IM.ConflictError, AUTHORITY_CHANGED):
            self.persist()
        self.assertEqual(len(self.rows()), 2)

    def test_replay_with_edited_dispatch_or_missing_blob_is_refused(self):
        self.persist()
        edited = joined()
        edited['dispatch']['argument_consistency']['synthetic_private_marker'] = 'changed'
        edited['dispatch_hash'] = digest_of(edited['dispatch'])
        with self.assertRaises(IM.ConflictError):
            self.persist(edited)

        first_blob = self.record()['blob_hashes'][0]
        self.blobs._path(BRAIN, first_blob).unlink()
        with self.assertRaises(AssetUnavailable):
            self.persist()
        self.assert_single_event()

    def test_authority_is_asked_again_once_the_blob_is_written(self):
        write_for_real = self.blobs.write

        def write_and_turn_policy_off(brain, raw):
            written = write_for_real(brain, raw)
            latest_connection = self.calls[-1]
            latest_connection.execute("INSERT INTO improvement_policies VALUES('brain-a','off',1)")
            return written

        with patch.object(self.blobs, 'write', side_effect=write_and_turn_policy_off):
            with self.assertRaisesRegex(IM.ConflictError, AUTHORITY_CHANGED):
                self.persist()
        self.assert_authority_checks(2)
        self.assert_nothing_written()

    def test_hash_mismatch_is_stored_as_deny_even_when_authority_allows(self):
        observation = joined()
        comparison = observation['image']['comparison']
        comparison['actual']['sha256'] = 'd' * 64
        comparison['matches'] = False
        self.reseal(observation)

        self.assertEqual(self.persist(observation)['decision'], 'deny')
        stored_audit = self.record()
        self.assertEqual(stored_audit['decision'], 'deny')

    def test_pairing_hash_and_scope_faults_are_refused_before_any_signal(self):
        faults = (
            lambda record: record.update(native_pid=True),
            lambda record: record.update(worker_birth=401),
            lambda record: record.update(dispatch_hash='0' * 64),
            lambda record: record['image'].update(observation_hash='0' * 64),
            lambda record: record.update(unexpected='raw-capability'),
        )
        for fault in faults:
            damaged = joined()
            fault(damaged)
            with self.subTest(mutate=fault):
                with self.assertRaises(ValueError):
                    self.persist(damaged)
        with self.assertRaises(ValueError):
            self.decisions.persist(self.owner, joined(), scope_hash='invalid', current=self.current)
        # No row was written and the authority hook was never called.
        self.assert_nothing_written()
        self.assertEqual(self.calls, [])

    def test_hook_cannot_alter_the_kept_observation_or_flip_a_stored_allow(self):
        observation = joined()
        snapshot = deepcopy(observation)

        def allow_and_vandalise(connection, handed):
            answer = self.current(connection, handed)
            handed['dispatch']['argument_consistency'].clear()
            return answer

        self.persist(observation, current=allow_and_vandalise)
        self.assertEqual(observation, snapshot)
        first_blob = self.record()['blob_hashes'][0]
        self.assertEqual(json.loads(self.blobs.read(BRAIN, first_blob)), snapshot)
        # A later replay cannot turn the stored 'allow' into 'deny'.
        with self.assertRaises(IM.ConflictError):
            self.persist(current=lambda connection, handed: 'deny')
        self.assert_single_event()

    def test_only_the_account_owner_with_a_plain_sync_hook_may_persist(self):
        async def coroutine_hook(connection, handed):
            return 'allow'

        unacceptable_hooks = (None, coroutine_hook, lambda connection, handed: True)
        for hook in unacceptable_hooks:
            with self.subTest(callback=hook):
                with self.assertRaises(ValueError):
                    self.persist(current=hook)
        agent = fixture.RS.Principal('agent', 'agent', BRAIN)
        with self.assertRaises(PermissionError):
            self.decisions.persist(agent, joined(), scope_hash=self.scope, current=self.current)
        self.assert_nothing_written()


if __name__ == '__main__':
    unittest.main()
