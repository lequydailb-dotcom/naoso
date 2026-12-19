"""Private compose consent of the owner, with its current-state history.

Nothing runs and no model is asked. The two-arm fixture drives the real SQL, Fernet, source,
candidate and report code. Its result cells come from synthetic_storage_fixture and its admission
availability is the upstream synthetic one, so neither shows native, account or business
readiness. Only a genuine host owner call may write the permission records looked at here.

Other test files reuse ``ComposePermissionTests`` and ``DENIED`` along with the helpers
``authorize``, ``rows``, ``authorization_events`` and ``counts_without_exposures``.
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
from improvement_store import ConflictError, _hash
from improvement_blobs import AssetUnavailable, MAX_ASSET_BYTES
from improvement_compose_inputs import ComposeInputs
import test_improvement_compose_inputs as fixtures

EXPERIMENT_ID = 'association-experiment'
# Every key a saved or revoked authorization shows, and nothing else.
PUBLIC_KEYS = frozenset(
    [
        'authorization_id',
        'experiment_id',
        'context_id',
        'input_hash',
        'basis_hash',
        'guard_blob_hash',
        'experiment_generation',
        'generation',
        'status',
    ]
)
DENIED = (PermissionError, ConflictError, AssetUnavailable, ValueError)
READINESS_CLAIMS = ['supported', 'account_ready', 'native_ready', 'activation_eligible']


def holds(tree, wanted):
    """Whether `wanted` is `tree` itself or sits somewhere among its dict values or list items."""
    if tree == wanted:
        return True
    if type(tree) is dict:
        tree = list(tree.values())
    elif type(tree) is not list:
        return False
    return any(holds(part, wanted) for part in tree)


def forbid(reason):
    return {'side_effect': AssertionError(reason)}


def without_exposures(counts):
    return {name: n for name, n in counts.items() if name != 'improvement_case_exposures'}


class Rollback(Exception):
    """Raised on purpose so a transaction never commits."""


class ComposePermissionTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.find_spec('improvement_compose_permissions')
        self.assertIsNotNone(spec, 'Actual host-owned ComposePermissions service is absent')
        module = importlib.import_module('improvement_compose_permissions')
        base = fixtures.ComposeInputTests()
        self.f = base
        base.setUp()
        self.addCleanup(
            lambda: self.assertTrue(base.doCleanups(), 'Actual two-arm fixture cleanup failed')
        )
        self.service = module.ComposePermissions(base.plans)
        self.assets, self.store, self.owner = base.assets, base.store, base.owner

    # Helpers shared with other files

    def authorize(self, *, key='owner-compose-consent', generation=None):
        if generation is None:
            generation = self.f.generation
        return self.service.authorize(
            self.owner, EXPERIMENT_ID, expected_generation=generation, event_key=key
        )

    def rows(self, table):
        with closing(self.store._conn()) as conn:
            return [dict(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]

    def authorization_events(self):
        return [e for e in self.rows('improvement_events') if e['operation'] == 'compose_authorize']

    def counts_without_exposures(self):
        return without_exposures(self.f.counts())

    # Local helpers

    def live_state(self, consent, *, owner=None):
        who = self.owner if owner is None else owner
        with closing(self.store._conn()) as conn:
            return self.service.current(conn, who, consent['authorization_id'])

    def revoke(self, grant_id, generation, key, principal=None):
        who = self.owner if principal is None else principal
        return self.service.revoke(who, grant_id, expected_generation=generation, event_key=key)

    def blob(self, digest):
        return self.assets.blobs.read(self.owner.brain_id, digest)

    def blob_file(self, digest):
        return self.assets.blobs._path(self.owner.brain_id, digest)

    def go_cold(self):
        self.assets.set_policy(
            self.owner,
            'off',
            expected_version=self.assets.get_policy(self.owner)['version'],
            event_key='compose-permission-off',
        )

    def test_owner_consent_saves_exact_links_and_a_small_encrypted_guard_without_dispatch(self):
        start = self.counts_without_exposures()
        with closing(self.store._conn()) as conn:
            experiment_row = dict(conn.execute('SELECT * FROM improvement_experiments').fetchone())

        consent = self.authorize()
        self.assertEqual(set(consent), PUBLIC_KEYS)
        expected_ids = (EXPERIMENT_ID, self.f.lineage.value['context_id'], self.f.generation)
        got_ids = (
            consent['experiment_id'],
            consent['context_id'],
            consent['experiment_generation'],
        )
        self.assertEqual(got_ids, expected_ids)
        self.assertEqual((consent['generation'], consent['status']), (1, 'active'))

        # Exactly one authorization row, one grant row and one audit event, all on the same ids.
        auth_rows = self.rows('improvement_compose_authorizations')
        grant_rows = self.rows('improvement_compose_grants')
        self.assertEqual(len(auth_rows), 1)
        self.assertEqual(len(grant_rows), 1)
        auth_row, grant_row = auth_rows[0], grant_rows[0]
        self.assertEqual(auth_row['id'], consent['authorization_id'])
        self.assertEqual(auth_row['actor'], self.owner.by)
        for key in ['experiment_id', 'context_id', 'input_hash', 'basis_hash']:
            self.assertEqual(auth_row[key], consent[key])
        self.assertEqual(
            (grant_row['authorization_id'], grant_row['status'], grant_row['generation']),
            (consent['authorization_id'], 'active', 1),
        )
        audit = self.authorization_events()
        self.assertEqual(len(audit), 1)
        logged = json.loads(audit[0]['result_json'])
        linked = ['authorization_id', 'input_hash', 'basis_hash', 'guard_blob_hash']
        for key in linked + ['experiment_generation']:
            self.assertEqual(logged[key], consent[key])

        state = self.live_state(consent)
        self.assertTrue({'data', 'basis', 'prepared'} <= set(state))
        self.assertEqual(_hash(state['data']), consent['input_hash'])
        self.assertEqual(_hash(state['basis']), consent['basis_hash'])
        self.assertEqual(state['data']['kind'], 'body_compose_projection')
        self.assertEqual(json.loads(self.blob(consent['input_hash'])), state['data'])
        self.assertEqual(json.loads(self.blob(consent['basis_hash'])), state['basis'])

        # The guard stays small, binds the experiment row and keeps links instead of bulk text.
        raw_guard = self.blob(consent['guard_blob_hash'])
        guard_text = raw_guard.decode()
        self.assertLessEqual(len(raw_guard), MAX_ASSET_BYTES)
        self.assertTrue(
            holds(json.loads(raw_guard), experiment_row),
            'guard must bind the exact original experiment row',
        )
        self.assertNotIn(
            'technical-baseline', guard_text, 'guard stores links, not bulk trial artifact text'
        )
        self.assertNotIn('private-owner-answer-', guard_text)
        for key in ['input_hash', 'basis_hash', 'guard_blob_hash']:
            on_disk = self.blob_file(consent[key]).read_bytes()
            self.assertTrue(on_disk.startswith(b'enc:'))

        # History only grows, and giving consent dispatches nothing.
        with self.assertRaises(sqlite3.IntegrityError), self.store._Tx(self.store) as connection:
            connection.execute('DELETE FROM improvement_compose_authorizations')
        self.assertEqual(self.counts_without_exposures(), start)
        self.assertEqual(self.rows('improvement_operations'), [])
        self.assertEqual(self.rows('improvement_compositions'), [])
        record = self.f.plans.records.get(self.owner, EXPERIMENT_ID)
        self.assertEqual(record['generation'], self.f.generation)

    def test_cold_reads_revokes_and_replays_never_decrypt_rebuild_or_revive(self):
        consent = self.authorize()
        grant_id = consent['authorization_id']
        with self.assertRaises(DENIED):
            self.revoke(grant_id, 1, 'foreign-revoke-compose', self.f.host_files.other)
        with self.assertRaises(ConflictError):
            self.revoke(grant_id, 99, 'stale-revoke-compose')

        self.go_cold()
        self.f.host_files.protected.write_bytes(b'The owner changed the rules after consenting.\n')
        start = self.counts_without_exposures()

        # With the policy off, reading metadata may not decrypt, observe or rebuild anything.
        blobs, host = self.assets.blobs, self.f.plan_fixture.host
        no_decrypt = patch.object(
            blobs, 'read', **forbid('Cold permission metadata must not decrypt')
        )
        no_observe = patch.object(
            host, '_snapshot_observe', **forbid('Cold metadata must not observe')
        )
        no_build = patch.object(
            ComposeInputs, 'build', **forbid('Cold metadata must not rebuild input')
        )
        with no_decrypt, no_observe, no_build:
            self.assertEqual(self.service.get(self.owner, grant_id), consent)
            listing = self.service.list(self.owner, EXPERIMENT_ID)
            items = listing['items'] if type(listing) is dict else listing
            self.assertEqual(items, [consent])

            withdrawn = self.revoke(grant_id, 1, 'owner-revoke-compose')
            self.assertEqual(set(withdrawn), PUBLIC_KEYS)
            self.assertEqual((withdrawn['generation'], withdrawn['status']), (2, 'revoked'))
            self.assertEqual(
                self.authorize(),
                withdrawn,
                'historical authorize replay returns current grant state',
            )
            self.assertEqual(self.service.get(self.owner, grant_id), withdrawn)
            # The same revoke again is a no-op; a fresh key on the old generation is stale.
            self.assertEqual(self.revoke(grant_id, 1, 'owner-revoke-compose'), withdrawn)
            with self.assertRaises(ConflictError):
                self.revoke(grant_id, 1, 'new-stale-revoke-compose')

        self.assertEqual(len(self.authorization_events()), 1)
        self.assertEqual(len(self.rows('improvement_compose_grants')), 1)
        self.assertEqual(self.counts_without_exposures(), start)
        with self.assertRaises(DENIED):
            self.live_state(consent)

    def test_live_state_checks_brain_fresh_source_and_exact_experiment_generation(self):
        consent = self.authorize()
        self.assertEqual(_hash(self.live_state(consent)['data']), consent['input_hash'])
        with self.assertRaises(DENIED):
            self.live_state(consent, owner=self.f.host_files.other)

        with self.assertRaises(Rollback), self.store._Tx(self.store) as connection:
            connection.execute('UPDATE improvement_experiments SET generation=generation+1')
            with self.assertRaises(DENIED):
                self.service.current(connection, self.owner, consent['authorization_id'])
            raise Rollback()

        history = self.rows('improvement_events')
        self.f.host_files.protected.write_bytes(
            b'The protected owner rules moved while consent was still active.\n'
        )
        with self.assertRaises(DENIED):
            self.live_state(consent)
        self.assertEqual(self.rows('improvement_events'), history)
        self.assertEqual(
            self.service.get(self.owner, consent['authorization_id'])['status'],
            'active',
            'source refusal does not rewrite cold permission history',
        )

    def test_late_policy_or_domain_change_rolls_consent_back_but_keeps_prior_input(self):
        real_event = self.assets._event
        initial = without_exposures(self.f.before)
        brain = self.owner.brain_id

        def policy_off(connection, principal):
            connection.execute(
                "INSERT INTO improvement_policies(brain_id,mode,version) VALUES(?,'off',1) "
                "ON CONFLICT(brain_id) DO UPDATE SET mode='off',version=version+1",
                (brain,),
            )

        def qualification_opens(connection, principal):
            run = 'e' * 64
            real_event(
                connection,
                principal,
                f'native-qualification:{run}',
                'native_qualification_session',
                {'run_hash': run},
                {'unanchored_refusal_control': True},
            )

        for label, meddle in [('policy', policy_off), ('domain', qualification_opens)]:
            with self.subTest(mode=label):
                hits = []

                def meddling_event(connection, principal, key, operation, payload, result):
                    if operation == 'compose_authorize':
                        meddle(connection, principal)
                        hits.append(True)
                    return real_event(connection, principal, key, operation, payload, result)

                spy = patch.object(self.assets, '_event', side_effect=meddling_event)
                with spy, self.assertRaises(DENIED):
                    self.authorize(key=f'late-compose-consent-{label}')
                self.assertEqual(hits, [True])
                for table in ['improvement_compose_authorizations', 'improvement_compose_grants']:
                    self.assertEqual(self.rows(table), [])
                self.assertEqual(self.authorization_events(), [])
                # The earlier, valid input transaction may stay published and exposed, since the
                # failed consent is a separate atomic step.
                self.assertEqual(len(self.f.input_events()), 1)
                self.assertEqual(self.counts_without_exposures(), initial)

    def test_live_state_reads_through_a_query_only_connection_without_building_or_writing(self):
        consent = self.authorize()
        grant_id = consent['authorization_id']
        history = self.rows('improvement_events')
        exposures = self.f.exposure_rows()
        totals = self.f.counts()
        with closing(self.store._conn()) as connection:
            connection.execute('PRAGMA query_only=ON')
            no_build = patch.object(
                ComposeInputs, 'build', **forbid('Current may not rebuild/publicly publish')
            )
            no_writer = patch.object(self.store, '_Tx', **forbid('Current may not open a writer'))
            no_event = patch.object(
                self.assets, '_event', **forbid('Current may not append an event')
            )
            with no_build, no_writer, no_event:
                state = self.service.current(connection, self.owner, grant_id)
        self.assertEqual(_hash(state['data']), consent['input_hash'])
        self.assertEqual(_hash(state['basis']), consent['basis_hash'])
        self.assertIn('prepared', state)
        for claim in READINESS_CLAIMS:
            self.assertNotIn(claim, state)
        self.assertEqual(self.rows('improvement_events'), history)
        self.assertEqual(self.f.exposure_rows(), exposures)
        self.assertEqual(self.f.counts(), totals)
        # A connection to an unrelated database is no substitute for the store.
        with closing(sqlite3.connect(':memory:')) as elsewhere:
            with self.assertRaises((*DENIED, TypeError)):
                self.service.current(elsewhere, self.owner, grant_id)

    def test_broken_guard_ciphertext_refuses_live_state_but_leaves_cold_metadata(self):
        consent = self.authorize()
        guard_file = self.blob_file(consent['guard_blob_hash'])
        self.assertTrue(guard_file.is_relative_to(self.assets.blobs.root))
        good = guard_file.read_bytes()
        history = self.rows('improvement_events')
        guard_file.write_bytes(b'enc:deliberately-invalid-control')
        try:
            with self.assertRaises((AssetUnavailable, ValueError, InvalidToken)):
                self.live_state(consent)
            self.assertEqual(self.service.get(self.owner, consent['authorization_id']), consent)
            self.assertEqual(self.rows('improvement_events'), history)
        finally:
            guard_file.write_bytes(good)


if __name__ == '__main__':
    unittest.main()
