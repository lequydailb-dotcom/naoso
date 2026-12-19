"""The owner's private compose consent and its current-state history.

No operation runs and no model is queried. The two-arm fixture goes through real SQL,
Fernet, source, candidate and report code; its result cells are the explicit
synthetic_storage_fixture and its admission availability is the upstream synthetic one.
Neither proves native, account or business readiness. Only a real host owner call may
create the permission records checked here.

``ComposePermissionTests`` and ``DENIED`` are reused by other test files, together with the
helpers ``authorize``, ``rows``, ``authorization_events`` and ``counts_without_exposures``.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from cryptography.fernet import InvalidToken
import improvement_store as IM
from improvement_blobs import AssetUnavailable, MAX_ASSET_BYTES
from improvement_compose_inputs import ComposeInputs
import test_improvement_compose_inputs as fixtures


EXPERIMENT_ID = 'association-experiment'
# The exact public shape of a saved or revoked authorization.
SAVED_FIELDS = {
    'authorization_id',
    'experiment_id',
    'context_id',
    'input_hash',
    'basis_hash',
    'guard_blob_hash',
    'experiment_generation',
    'generation',
    'status',
}
DENIED = (PermissionError, IM.ConflictError, AssetUnavailable, ValueError)


def nested_contains(value, expected):
    """True when ``expected`` equals ``value`` or any dict value / list item inside it."""
    if value == expected:
        return True
    if type(value) is dict:
        children = value.values()
    elif type(value) is list:
        children = value
    else:
        return False
    return any(nested_contains(child, expected) for child in children)


def blocked(message):
    return {'side_effect': AssertionError(message)}


class ComposePermissionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_compose_permissions'),
            'Actual host-owned ComposePermissions service is absent',
        )
        permissions = importlib.import_module('improvement_compose_permissions')
        self.f = fixtures.ComposeInputTests()
        self.f.setUp()
        self.addCleanup(
            lambda: self.assertTrue(self.f.doCleanups(), 'Actual two-arm fixture cleanup failed')
        )
        self.service = permissions.ComposePermissions(self.f.plans)
        self.assets = self.f.assets
        self.store = self.f.store
        self.owner = self.f.owner

    def authorize(self, *, key='owner-compose-consent', generation=None):
        expected = self.f.generation if generation is None else generation
        return self.service.authorize(
            self.owner, EXPERIMENT_ID, expected_generation=expected, event_key=key
        )

    def rows(self, table):
        with closing(self.store._conn()) as connection:
            cursor = connection.execute('SELECT * FROM ' + table + ' ORDER BY rowid')
            return [dict(row) for row in cursor]

    def authorization_events(self):
        events = self.rows('improvement_events')
        return [event for event in events if event['operation'] == 'compose_authorize']

    def counts_without_exposures(self):
        counts = self.f.counts()
        return {table: n for table, n in counts.items() if table != 'improvement_case_exposures'}

    def current(self, saved, *, owner=None):
        principal = self.owner if owner is None else owner
        with closing(self.store._conn()) as connection:
            return self.service.current(connection, principal, saved['authorization_id'])

    @staticmethod
    def contains(value, expected):
        return nested_contains(value, expected)

    def revoke(self, authorization_id, generation, key, principal=None):
        return self.service.revoke(
            self.owner if principal is None else principal,
            authorization_id,
            expected_generation=generation,
            event_key=key,
        )

    def read_blob(self, digest):
        return self.assets.blobs.read(self.owner.brain_id, digest)

    def test_explicit_account_owner_permission_persists_exact_immutable_links_and_small_encrypted_guard_without_dispatch(
        self,
    ):
        counts_before = self.counts_without_exposures()
        with closing(self.store._conn()) as connection:
            experiment_row = dict(
                connection.execute('SELECT * FROM improvement_experiments').fetchone()
            )

        saved = self.authorize()
        self.assertEqual(set(saved), SAVED_FIELDS)
        self.assertEqual(
            (saved['experiment_id'], saved['context_id'], saved['experiment_generation']),
            (EXPERIMENT_ID, self.f.lineage.value['context_id'], self.f.generation),
        )
        self.assertEqual((saved['generation'], saved['status']), (1, 'active'))

        # One authorization row, one grant row, one audit event, all pointing at the same ids.
        authorizations = self.rows('improvement_compose_authorizations')
        grants = self.rows('improvement_compose_grants')
        self.assertEqual(len(authorizations), 1)
        self.assertEqual(len(grants), 1)
        authorization = authorizations[0]
        self.assertEqual(authorization['id'], saved['authorization_id'])
        self.assertEqual(authorization['actor'], self.owner.by)
        for field in ('experiment_id', 'context_id', 'input_hash', 'basis_hash'):
            self.assertEqual(authorization[field], saved[field])
        grant = grants[0]
        self.assertEqual(
            (grant['authorization_id'], grant['status'], grant['generation']),
            (saved['authorization_id'], 'active', 1),
        )
        events = self.authorization_events()
        self.assertEqual(len(events), 1)
        event_result = json.loads(events[0]['result_json'])
        for field in (
            'authorization_id',
            'input_hash',
            'basis_hash',
            'guard_blob_hash',
            'experiment_generation',
        ):
            self.assertEqual(event_result[field], saved[field])

        current = self.current(saved)
        self.assertTrue({'data', 'basis', 'prepared'} <= set(current))
        self.assertEqual(IM._hash(current['data']), saved['input_hash'])
        self.assertEqual(IM._hash(current['basis']), saved['basis_hash'])
        self.assertEqual(current['data']['kind'], 'body_compose_projection')
        self.assertEqual(json.loads(self.read_blob(saved['input_hash'])), current['data'])
        self.assertEqual(json.loads(self.read_blob(saved['basis_hash'])), current['basis'])

        # The guard is small, binds the experiment row and stores links rather than bulk text.
        guard_bytes = self.read_blob(saved['guard_blob_hash'])
        guard = json.loads(guard_bytes)
        self.assertLessEqual(len(guard_bytes), MAX_ASSET_BYTES)
        self.assertTrue(
            self.contains(guard, experiment_row),
            'guard must bind the exact original experiment row',
        )
        self.assertNotIn(
            'technical-baseline',
            guard_bytes.decode(),
            'guard stores links, not bulk trial artifact text',
        )
        self.assertNotIn('private-owner-answer-', guard_bytes.decode())
        for field in ('input_hash', 'basis_hash', 'guard_blob_hash'):
            stored = self.assets.blobs._path(self.owner.brain_id, saved[field]).read_bytes()
            self.assertTrue(stored.startswith(b'enc:'))

        # History is append-only, and consenting dispatches nothing.
        with self.assertRaises(sqlite3.IntegrityError), self.store._Tx(self.store) as connection:
            connection.execute('DELETE FROM improvement_compose_authorizations')
        self.assertEqual(self.counts_without_exposures(), counts_before)
        self.assertEqual(self.rows('improvement_operations'), [])
        self.assertEqual(self.rows('improvement_compositions'), [])
        self.assertEqual(
            self.f.plans.records.get(self.owner, EXPERIMENT_ID)['generation'],
            self.f.generation,
        )

    def test_cold_listing_get_revocation_and_authorize_replay_after_off_never_decrypt_refresh_or_revive(
        self,
    ):
        saved = self.authorize()
        authorization_id = saved['authorization_id']
        with self.assertRaises(DENIED):
            self.revoke(authorization_id, 1, 'foreign-revoke-compose', self.f.host_files.other)
        with self.assertRaises(IM.ConflictError):
            self.revoke(authorization_id, 99, 'stale-revoke-compose')

        self.assets.set_policy(
            self.owner,
            'off',
            expected_version=self.assets.get_policy(self.owner)['version'],
            event_key='compose-permission-off',
        )
        self.f.host_files.protected.write_bytes(b'Owner rules changed after consent.\n')
        counts_before = self.counts_without_exposures()

        # With the policy off, metadata reads must not decrypt, observe or rebuild anything.
        with (
            patch.object(
                self.assets.blobs, 'read', **blocked('Cold permission metadata must not decrypt')
            ),
            patch.object(
                self.f.plan_fixture.host,
                '_snapshot_observe',
                **blocked('Cold metadata must not observe'),
            ),
            patch.object(ComposeInputs, 'build', **blocked('Cold metadata must not rebuild input')),
        ):
            self.assertEqual(self.service.get(self.owner, authorization_id), saved)
            listing = self.service.list(self.owner, EXPERIMENT_ID)
            listed_items = listing['items'] if type(listing) is dict else listing
            self.assertEqual(listed_items, [saved])

            revoked = self.revoke(authorization_id, 1, 'owner-revoke-compose')
            self.assertEqual(set(revoked), SAVED_FIELDS)
            self.assertEqual((revoked['generation'], revoked['status']), (2, 'revoked'))
            self.assertEqual(
                self.authorize(), revoked, 'historical authorize replay returns current grant state'
            )
            self.assertEqual(self.service.get(self.owner, authorization_id), revoked)
            # Replaying the same revoke is idempotent; a new key with the old generation is stale.
            self.assertEqual(self.revoke(authorization_id, 1, 'owner-revoke-compose'), revoked)
            with self.assertRaises(IM.ConflictError):
                self.revoke(authorization_id, 1, 'new-stale-revoke-compose')

        self.assertEqual(len(self.authorization_events()), 1)
        self.assertEqual(len(self.rows('improvement_compose_grants')), 1)
        self.assertEqual(self.counts_without_exposures(), counts_before)
        with self.assertRaises(DENIED):
            self.current(saved)

    def test_active_checks_actual_brain_and_fresh_protected_source_and_exact_experiment_state(
        self,
    ):
        saved = self.authorize()
        self.assertEqual(IM._hash(self.current(saved)['data']), saved['input_hash'])
        with self.assertRaises(DENIED):
            self.current(saved, owner=self.f.host_files.other)

        class RollbackSignal(Exception):
            """Raised on purpose so the transaction below never commits."""

        with self.assertRaises(RollbackSignal), self.store._Tx(self.store) as connection:
            connection.execute('UPDATE improvement_experiments SET generation=generation+1')
            with self.assertRaises(DENIED):
                self.service.current(connection, self.owner, saved['authorization_id'])
            raise RollbackSignal()

        events_before = self.rows('improvement_events')
        self.f.host_files.protected.write_bytes(
            b'Protected owner rules drift while compose consent remains active.\n'
        )
        with self.assertRaises(DENIED):
            self.current(saved)
        self.assertEqual(self.rows('improvement_events'), events_before)
        self.assertEqual(
            self.service.get(self.owner, saved['authorization_id'])['status'],
            'active',
            'source refusal does not rewrite cold permission history',
        )

    def test_late_policy_or_domain_change_in_authorization_signal_rolls_back_consent_but_not_prior_input(
        self,
    ):
        real_event = self.assets._event
        counts_at_start = {
            table: n for table, n in self.f.before.items() if table != 'improvement_case_exposures'
        }

        def turn_policy_off(connection, principal):
            connection.execute(
                "INSERT INTO improvement_policies(brain_id,mode,version) VALUES(?,'off',1) "
                "ON CONFLICT(brain_id) DO UPDATE SET mode='off',version=version+1",
                (self.owner.brain_id,),
            )

        def open_qualification_domain(connection, principal):
            real_event(
                connection,
                principal,
                'native-qualification:' + 'e' * 64,
                'native_qualification_session',
                {'run_hash': 'e' * 64},
                {'unanchored_refusal_control': True},
            )

        for mode, interfere in (('policy', turn_policy_off), ('domain', open_qualification_domain)):
            with self.subTest(mode=mode):
                interfered = []

                def event_with_late_change(connection, principal, key, operation, payload, result):
                    if operation == 'compose_authorize':
                        interfere(connection, principal)
                        interfered.append(True)
                    return real_event(connection, principal, key, operation, payload, result)

                with (
                    patch.object(self.assets, '_event', side_effect=event_with_late_change),
                    self.assertRaises(DENIED),
                ):
                    self.authorize(key='late-compose-consent-' + mode)
                self.assertEqual(interfered, [True])
                self.assertEqual(self.rows('improvement_compose_authorizations'), [])
                self.assertEqual(self.rows('improvement_compose_grants'), [])
                self.assertEqual(self.authorization_events(), [])
                # The earlier, legitimate input transaction may stay published and exposed:
                # the failed consent is its own atomic step.
                self.assertEqual(len(self.f.input_events()), 1)
                self.assertEqual(self.counts_without_exposures(), counts_at_start)

    def test_active_uses_real_query_only_db_conn_without_public_build_or_any_writer(self):
        saved = self.authorize()
        events_before = self.rows('improvement_events')
        exposures_before = self.f.exposure_rows()
        counts_before = self.f.counts()
        with closing(self.store._conn()) as connection:
            connection.execute('PRAGMA query_only=ON')
            with (
                patch.object(
                    ComposeInputs, 'build', **blocked('Current may not rebuild/publicly publish')
                ),
                patch.object(self.store, '_Tx', **blocked('Current may not open a writer')),
                patch.object(self.assets, '_event', **blocked('Current may not append an event')),
            ):
                current = self.service.current(connection, self.owner, saved['authorization_id'])
        self.assertEqual(IM._hash(current['data']), saved['input_hash'])
        self.assertEqual(IM._hash(current['basis']), saved['basis_hash'])
        self.assertTrue('prepared' in current)
        for readiness_claim in (
            'supported',
            'account_ready',
            'native_ready',
            'activation_eligible',
        ):
            self.assertNotIn(readiness_claim, current)
        self.assertEqual(self.rows('improvement_events'), events_before)
        self.assertEqual(self.f.exposure_rows(), exposures_before)
        self.assertEqual(self.f.counts(), counts_before)
        # A connection to some other database cannot stand in for the store.
        with closing(sqlite3.connect(':memory:')) as unrelated:
            with self.assertRaises((*DENIED, TypeError)):
                self.service.current(unrelated, self.owner, saved['authorization_id'])

    def test_encrypted_guard_corruption_refuses_active_without_damaging_cold_permission_metadata(
        self,
    ):
        saved = self.authorize()
        guard_path = self.assets.blobs._path(self.owner.brain_id, saved['guard_blob_hash'])
        self.assertTrue(guard_path.is_relative_to(self.assets.blobs.root))
        original_ciphertext = guard_path.read_bytes()
        events_before = self.rows('improvement_events')
        try:
            guard_path.write_bytes(b'enc:deliberately-invalid-control')
            with self.assertRaises((AssetUnavailable, ValueError, InvalidToken)):
                self.current(saved)
            self.assertEqual(self.service.get(self.owner, saved['authorization_id']), saved)
            self.assertEqual(self.rows('improvement_events'), events_before)
        finally:
            guard_path.write_bytes(original_ciphertext)


if __name__ == '__main__':
    unittest.main()
