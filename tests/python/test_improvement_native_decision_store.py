"""Host image decisions stored in real SQLite plus encrypted blobs; nothing native launches.

Other test files borrow joined(), decisions, fixture and DecisionStoreTests' helpers
(setUp, current, persist, rows, record), so those names stay put.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib
import json
import unittest
from contextlib import closing
from unittest.mock import patch

import test_improvement_store as fixture
import test_improvement_native_observation as grammar
import improvement_store as IM
from improvement_blobs import AssetUnavailable

try:
    decisions = importlib.import_module('improvement_native_decisions')
except ModuleNotFoundError as error:
    if error.name != 'improvement_native_decisions':
        raise
    decisions = None

# Fields of the image observation that are framing rather than hashed content.
_FRAMING_KEYS = (
    'version',
    'type',
    'sequence',
    'launch_nonce',
    'worker_pid',
    'worker_birth',
    'observation_hash',
)
_PAIRED_FROM_BODY = ('purpose', 'nonce', 'native_pid', 'native_birth', 'observation_hash')


def _sha256_canonical(value, **options):
    return hashlib.sha256(grammar.canonical(value, **options)).hexdigest()


def _sample_dispatch():
    return {
        'version': 1,
        'purpose': 'query',
        'basis': 'native_argument_consistency',
        'argument_consistency': {
            'synthetic_private_marker': 'PRIVATE_DISPATCH_\u0111\u1ed1i_so\u00e1t\r\n'
        },
        'environment_hash': 'e' * 64,
        'source_policy_hash': 'a' * 64,
    }


def joined():
    """An image observation joined with its query dispatch, as the host stores it."""
    observed = grammar.image()
    body = observed['body']
    flat_image = {
        key: value
        for key, value in observed.items()
        if key not in ('source', 'source_sequence', 'body')
    }
    flat_image.update(body)
    dispatch = _sample_dispatch()
    return {
        'version': 2,
        'launch_nonce': flat_image['launch_nonce'],
        'worker_pid': flat_image['worker_pid'],
        'worker_birth': flat_image['worker_birth'],
        **{key: body[key] for key in _PAIRED_FROM_BODY},
        'dispatch_hash': _sha256_canonical(dispatch),
        'dispatch': dispatch,
        'image': flat_image,
    }


class DecisionStoreTests(unittest.TestCase):
    def setUp(self):
        fixture.ImprovementStoreTests.setUp(self)
        IM.ensure(self.rs)
        self.assertIsNotNone(decisions, 'durable native decision store missing')
        self.decisions = decisions.NativeImageDecisionStore(self.store)
        self.scope = '9' * 64
        # Every connection the live-authority callback was handed, in order.
        self.calls = []

    def current(self, connection, observation):
        """Live-authority callback: allow while the policy is still at version 0."""
        self.calls.append(connection)
        if self.store._policy(connection, 'brain-a')['version'] != 0:
            raise IM.ConflictError('current_authority_changed')
        self.assertEqual(observation['dispatch']['source_policy_hash'], 'a' * 64)
        return 'allow'

    def persist(self, value=None, **kwargs):
        observation = joined() if value is None else value
        authority = kwargs.pop('current', self.current)
        return self.decisions.persist(
            self.owner, observation, scope_hash=self.scope, current=authority, **kwargs
        )

    def rows(self):
        with closing(self.rs._conn()) as connection:
            return [dict(row) for row in connection.execute('SELECT * FROM improvement_events')]

    def record(self):
        return json.loads(self.rows()[0]['result_json'])

    def test_actual_encrypted_record_and_public_hash_only_audit(self):
        observation = joined()
        outcome = self.persist(observation)
        self.assertEqual(set(outcome), {'decision', 'durable_evidence_hash'})
        self.assertEqual(outcome['decision'], 'allow')
        record = self.record()
        self.assertEqual(outcome['durable_evidence_hash'], IM._hash(record))

        # The full observation lives only in the encrypted blobs, never in the audit row.
        plain = b''.join(self.blobs.read('brain-a', blob) for blob in record['blob_hashes'])
        self.assertEqual(json.loads(plain), observation)
        self.assertEqual(hashlib.sha256(plain).hexdigest(), record['joined_hash'])
        self.assertNotIn('PRIVATE_DISPATCH', self.rows()[0]['result_json'])
        blob_files = list((self.root / 'assets').rglob('*.enc'))
        self.assertTrue(blob_files)
        self.assertTrue(all(blob.read_text('ascii').startswith('enc:') for blob in blob_files))
        self.assertEqual(len(self.calls), 2)

    def test_exact_replay_rechecks_active_authority_and_does_not_duplicate_signal(self):
        first = self.persist()
        self.assertEqual(self.persist(), first)
        self.assertEqual(len(self.rows()), 1)
        # The replay asked the live authority again (two checks per persist).
        self.assertEqual(len(self.calls), 4)
        self.store.set_policy(self.owner, 'off', expected_version=0, event_key='policy-change-1')
        with self.assertRaisesRegex(IM.ConflictError, 'current_authority_changed'):
            self.persist()
        self.assertEqual(len(self.rows()), 2)

    def test_replay_refuses_modified_dispatch_and_absent_encrypted_evidence(self):
        self.persist()
        edited = joined()
        edited['dispatch']['argument_consistency']['synthetic_private_marker'] = 'changed'
        edited['dispatch_hash'] = _sha256_canonical(edited['dispatch'])
        with self.assertRaises(IM.ConflictError):
            self.persist(edited)

        self.blobs._path('brain-a', self.record()['blob_hashes'][0]).unlink()
        with self.assertRaises(AssetUnavailable):
            self.persist()
        self.assertEqual(len(self.rows()), 1)

    def test_authority_is_checked_again_after_actual_blob_write(self):
        real_write = self.blobs.write

        def write_then_switch_policy_off(brain, raw):
            blob = real_write(brain, raw)
            self.calls[-1].execute("INSERT INTO improvement_policies VALUES('brain-a','off',1)")
            return blob

        with patch.object(self.blobs, 'write', side_effect=write_then_switch_policy_off):
            with self.assertRaisesRegex(IM.ConflictError, 'current_authority_changed'):
                self.persist()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.rows(), [])

    def test_mismatch_is_durably_denied_even_if_active_callback_allows(self):
        observation = joined()
        image = observation['image']
        image['comparison']['actual']['sha256'] = 'd' * 64
        image['comparison']['matches'] = False
        # Re-seal the observation hash so only the mismatch itself is wrong.
        hashed = {key: image[key] for key in ('launch_nonce', 'worker_pid', 'worker_birth')}
        hashed.update({key: value for key, value in image.items() if key not in _FRAMING_KEYS})
        new_hash = _sha256_canonical(hashed, ascii=True)
        observation['observation_hash'] = image['observation_hash'] = new_hash

        self.assertEqual(self.persist(observation)['decision'], 'deny')
        self.assertEqual(self.record()['decision'], 'deny')

    def test_closed_pairing_hash_and_scope_refusals_precede_any_signal(self):
        broken_observations = [
            lambda value: value.update(native_pid=True),
            lambda value: value.update(worker_birth=401),
            lambda value: value.update(dispatch_hash='0' * 64),
            lambda value: value['image'].update(observation_hash='0' * 64),
            lambda value: value.update(unexpected='raw-capability'),
        ]
        for breakage in broken_observations:
            observation = joined()
            breakage(observation)
            with self.subTest(mutate=breakage), self.assertRaises(ValueError):
                self.persist(observation)
        with self.assertRaises(ValueError):
            self.decisions.persist(self.owner, joined(), scope_hash='invalid', current=self.current)
        # Nothing written and the live authority never consulted.
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.calls, [])

    def test_callback_cannot_mutate_retained_unparsed_observation_and_replay_allow_cannot_change(
        self,
    ):
        observation = joined()
        untouched = copy.deepcopy(observation)

        def allow_then_scribble(connection, handed):
            verdict = self.current(connection, handed)
            handed['dispatch']['argument_consistency'].clear()
            return verdict

        self.persist(observation, current=allow_then_scribble)
        self.assertEqual(observation, untouched)
        stored_blob = self.blobs.read('brain-a', self.record()['blob_hashes'][0])
        self.assertEqual(json.loads(stored_blob), untouched)
        # A stored 'allow' cannot be turned into 'deny' by a later replay.
        with self.assertRaises(IM.ConflictError):
            self.persist(current=lambda connection, handed: 'deny')
        self.assertEqual(len(self.rows()), 1)

    def test_account_owner_and_synchronous_closed_callback_required(self):
        async def async_authority(connection, handed):
            return 'allow'

        not_closed_callbacks = (None, async_authority, lambda connection, handed: True)
        for callback in not_closed_callbacks:
            with self.subTest(callback=callback), self.assertRaises(ValueError):
                self.persist(current=callback)
        agent = fixture.RS.Principal('agent', 'agent', 'brain-a')
        with self.assertRaises(PermissionError):
            self.decisions.persist(agent, joined(), scope_hash=self.scope, current=self.current)
        self.assertEqual(self.rows(), [])


if __name__ == '__main__':
    unittest.main()
