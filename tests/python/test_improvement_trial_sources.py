"""Host source inventories checked against real, immutable case rows in SQLite.

The inventories are made up by the test and the sealed blobs use a toy codec,
so no provider and no key store is ever touched.
"""

from _paths import ROOT, SERVER  # noqa: F401

import base64
import copy
import hashlib
import importlib.util
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import test_improvement_cases as fixtures
import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import AssetUnavailable, RevisionBlobs

if importlib.util.find_spec('improvement_trial_sources'):
    import improvement_trial_sources as sources
else:
    sources = None

# Snapshot manifest fields an inventory entry repeats word for word.
MANIFEST_FIELDS = (
    'source_ref',
    'source_version',
    'timezone',
    'data_period',
    'cutoff',
    'schema',
    'redaction',
    'sufficient_source',
)
COUNTED_TABLES = (
    'improvement_case_exposures',
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_events',
)
WRITE_ACTIONS = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}


def toy_seal(text):
    return 'enc:' + base64.b64encode(text.encode()).decode()


def toy_unseal(sealed):
    return base64.b64decode(sealed[4:]).decode()


def bad_inventory_values():
    """Every (field, value) pair a single inventory entry must refuse."""
    pairs = []
    for hash_field in ('identity', 'source_hash', 'fixture_hash'):
        pairs.extend((hash_field, bad) for bad in ('', 'A' * 64, 'g' * 64, False, None))
    pairs.extend(('permission_id', bad) for bad in ('', ' ', None, 3))
    pairs.extend(('permission_version', bad) for bad in (True, False, 0, -1, 1.0, '1', None))
    pairs.extend(('sufficient_source', bad) for bad in (False, 1, 'true', None))
    pairs.extend(('freshness_policy', bad) for bad in ('current', '', None, 1))
    pairs.extend(
        [
            ('timezone', 'not/a/timezone'),
            ('cutoff', '2026-09-01'),
            ('cutoff', 'yesterday'),
            ('source_ref', ''),
            ('source_version', ''),
            ('schema', {}),
            ('redaction', ''),
            ('data_period', ''),
        ]
    )
    return pairs


def read_hashes(read_spy):
    """Blob hashes a wrapped ``blobs.read`` was asked for."""
    return {call.args[1] for call in read_spy.call_args_list}


def table_counts(connection):
    return {
        table: connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
        for table in COUNTED_TABLES
    }


class SourceAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(sources, 'Host source authorization primitive is not implemented')
        self.f = fixtures.ImprovementCaseTests()
        self.f.setUp()
        # A reversible toy codec stands in for the key store. It proves nothing about crypto.
        self.blobs = RevisionBlobs(
            self.f.root / 'synthetic-sealed', encrypt=toy_seal, decrypt=toy_unseal
        )
        self.f.assets.blobs = self.blobs
        self.f.cases.blobs = self.blobs
        self.case_set, self.cases = self.f.case_set()
        pins = {
            'case_set_hash': self.case_set['manifest_hash'],
            'grant_hash': fixtures.digest('grant-a'),
        }
        self.request = {
            'case_set_id': self.case_set['case_set_id'],
            'case_id': 'case-1',
            'pins': pins,
        }
        self.inventory = []
        for position, case in enumerate(self.cases):
            self.inventory.append(self.entry(case['snapshot_ids'][0], position))

    def entry(self, snapshot_id, index=0):
        """Build the host inventory entry that matches one stored snapshot."""
        snapshot = self.f.cases.get_snapshot(self.f.owner, snapshot_id)
        manifest = snapshot['manifest']
        described = {field: manifest[field] for field in MANIFEST_FIELDS}
        described.update(
            identity=fixtures.digest('host-source-incarnation-' + str(index)),
            source_hash=snapshot['source_hash'],
            fixture_hash=snapshot['fixture_hash'],
            permission_id='host-authorized-source-' + str(index),
            permission_version=1,
            freshness_policy='snapshot_version',
        )
        return described

    def authorize(
        self, *, brain=None, request=None, inventory=None, blobs=None, baseline_content=None
    ):
        chosen_request = self.request if request is None else request
        chosen_inventory = self.inventory if inventory is None else inventory
        chosen_blobs = self.blobs if blobs is None else blobs
        with closing(self.f.rs._conn()) as connection:
            return sources.authorize_case(
                connection,
                brain or self.f.owner.brain_id,
                chosen_request,
                chosen_inventory,
                blobs=chosen_blobs,
                baseline_content=baseline_content,
            )

    def single_entry_copy(self):
        return copy.deepcopy(self.inventory[:1])

    def inventory_with(self, field, value):
        """Whole inventory, with one field of the first entry swapped."""
        changed = copy.deepcopy(self.inventory)
        changed[0][field] = value
        return changed

    def request_with_pin(self, pin, value):
        changed = copy.deepcopy(self.request)
        changed['pins'][pin] = value
        return changed

    def one_case_request(self, snapshot, case_id, event_key):
        """Store a single-case set around ``snapshot`` and return a request for it."""
        case = {**self.cases[0], 'id': case_id, 'snapshot_ids': [snapshot['snapshot_id']]}
        stored_set = self.f.cases.put_case_set(self.f.owner, [case], 43, event_key=event_key)
        pins = dict(self.request['pins'])
        pins['case_set_hash'] = stored_set['manifest_hash']
        return {'case_set_id': stored_set['case_set_id'], 'case_id': case_id, 'pins': pins}

    def test_validated_inventory_is_sorted_canonical_and_a_private_copy(self):
        caller_list = self.inventory[::-1]
        expected = sorted(copy.deepcopy(caller_list), key=IM._json)
        validated = sources.validate_inventory(caller_list)
        self.assertEqual(validated, expected)
        self.assertEqual(sources.validate_inventory(validated), validated)
        caller_list[0]['source_ref'] = 'caller changed metadata'
        self.assertEqual(validated, expected)
        self.assertEqual(sources.validate_inventory([]), [])

    def test_missing_or_unexpected_fields_make_the_inventory_invalid(self):
        for field in self.inventory[0]:
            short_entry = self.single_entry_copy()
            short_entry[0].pop(field)
            with self.subTest(missing=field), self.assertRaises(ValueError):
                sources.validate_inventory(short_entry)
        forbidden = ('snapshot_id', 'manifest_hash', 'grant_hash', 'credentials', 'access_token')
        for field in forbidden:
            padded_entry = self.single_entry_copy()
            padded_entry[0][field] = 'synthetic-never-output-this'
            with self.subTest(extra=field), self.assertRaises(ValueError):
                sources.validate_inventory(padded_entry)

    def test_secret_in_metadata_is_refused_and_never_echoed_back(self):
        secret = 'api_key=sk-' + 'x' * 40
        for field in ('source_ref', 'permission_id'):
            leaking_entry = self.single_entry_copy()
            leaking_entry[0][field] = 'synthetic-host-ref?' + secret
            with self.subTest(field=field):
                with self.assertRaises(ValueError) as caught:
                    sources.validate_inventory(leaking_entry)
                self.assertNotIn(secret, str(caught.exception))

    def test_each_malformed_hash_permission_or_snapshot_value_is_refused(self):
        for field, bad_value in bad_inventory_values():
            broken_entry = self.single_entry_copy()
            broken_entry[0][field] = bad_value
            with self.subTest(field=field, value=bad_value), self.assertRaises(ValueError):
                sources.validate_inventory(broken_entry)

    def test_wrong_container_nan_and_duplicates_are_refused(self):
        duplicated = [self.inventory[0], self.inventory[0]]
        for not_an_inventory in (None, {}, '[]', [1], duplicated):
            with self.assertRaises(ValueError):
                sources.validate_inventory(not_an_inventory)
        nan_entry = self.single_entry_copy()
        nan_entry[0]['permission_version'] = float('nan')
        with self.assertRaises(ValueError):
            sources.validate_inventory(nan_entry)

    def test_exact_match_passes_and_only_reads_the_owner_source_and_fixture(self):
        with patch.object(self.blobs, 'read', wraps=self.blobs.read) as read_spy:
            self.assertIsNone(self.authorize())
        first = self.inventory[0]
        self.assertEqual(read_hashes(read_spy), {first['source_hash'], first['fixture_hash']})
        brains_read = [call.args[0] for call in read_spy.call_args_list]
        self.assertTrue(all(brain == self.f.owner.brain_id for brain in brains_read))

    def test_either_freshness_policy_matches_the_captured_snapshot(self):
        for policy in ('snapshot_version', 'require_current_version'):
            self.assertIsNone(
                self.authorize(inventory=self.inventory_with('freshness_policy', policy))
            )

    def test_other_brain_unknown_case_or_wrong_set_hash_is_refused(self):
        with self.assertRaises(PermissionError):
            self.authorize(brain=self.f.other.brain_id)
        for field, unknown in (('case_id', 'absent-case'), ('case_set_id', 'absent-case-set')):
            missing_request = copy.deepcopy(self.request)
            missing_request[field] = unknown
            with self.assertRaises(PermissionError):
                self.authorize(request=missing_request)
        with self.assertRaises(IM.ConflictError):
            self.authorize(request=self.request_with_pin('case_set_hash', 'f' * 64))

    def test_shared_grant_does_not_cover_a_source_that_differs_in_any_field(self):
        drifted_values = {
            'source_ref': 'another-source',
            'source_version': 'v2',
            'source_hash': 'a' * 64,
            'fixture_hash': 'b' * 64,
            'timezone': 'UTC',
            'data_period': '2026-10',
            'cutoff': '2026-10-01T00:00:00+00:00',
            'schema': 'other-schema',
            'redaction': 'other-view',
        }
        for field, drifted in drifted_values.items():
            with self.subTest(field=field), self.assertRaises(PermissionError):
                self.authorize(inventory=self.inventory_with(field, drifted))
        with self.assertRaises(PermissionError):
            self.authorize(inventory=[])

    def test_second_case_under_the_same_grant_needs_its_own_inventory_entry(self):
        second_case = dict(self.request, case_id='case-2')
        with self.assertRaises(PermissionError):
            self.authorize(request=second_case, inventory=self.inventory[:1])

    def test_two_permissions_matching_one_source_is_ambiguous(self):
        rival = dict(self.inventory[0])
        rival.update(
            permission_id='other-valid-host-permission', permission_version=2, identity='e' * 64
        )
        with self.assertRaises(PermissionError):
            self.authorize(inventory=[*self.inventory, rival])

    def test_request_grant_must_equal_the_snapshot_grant(self):
        with self.assertRaises(PermissionError):
            self.authorize(request=self.request_with_pin('grant_hash', 'd' * 64))

    def test_redacted_source_reads_both_blobs_and_fails_when_one_is_gone(self):
        snapshot = self.f.snapshot(
            9,
            raw=b'synthetic raw CRLF\r\n',
            fixture=b'synthetic redacted\r\n',
            redaction='host-reviewed',
        )
        request = self.one_case_request(snapshot, 'redacted', 'redacted-set')
        inventory = [self.entry(snapshot['snapshot_id'])]
        with patch.object(self.blobs, 'read', wraps=self.blobs.read) as read_spy:
            self.authorize(request=request, inventory=inventory)
        self.assertEqual(read_hashes(read_spy), {snapshot['source_hash'], snapshot['fixture_hash']})
        self.blobs._path(self.f.owner.brain_id, snapshot['source_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            self.authorize(request=request, inventory=inventory)

    def test_baseline_that_embeds_a_full_raw_or_fixture_body_is_refused(self):
        raw_body = b'private raw source\r\n'
        fixture_body = b'redacted solver fixture\r\n'
        snapshot = self.f.snapshot(
            12, raw=raw_body, fixture=fixture_body, redaction='host-reviewed'
        )
        request = self.one_case_request(snapshot, 'embedded', 'embedded-fixture-set')
        inventory = [self.entry(snapshot['snapshot_id'])]
        for body in (raw_body, fixture_body):
            wrapped = 'Owner prefix\n' + body.decode() + 'Owner suffix\n'
            with self.assertRaisesRegex(PermissionError, 'context_overlap'):
                self.authorize(request=request, inventory=inventory, baseline_content=wrapped)
        # The overlap check compares exact full bodies only. Rewriting CRLF as LF
        # gives different bytes, so that baseline is allowed.
        lf_only = (raw_body + fixture_body).decode().replace('\r\n', '\n')
        self.assertIsNone(
            self.authorize(request=request, inventory=inventory, baseline_content=lf_only)
        )

    def test_empty_bodies_do_not_count_as_found_inside_every_baseline(self):
        snapshot = self.f.snapshot(13, raw=b'', fixture=b'')
        request = self.one_case_request(snapshot, 'empty', 'empty-fixture-set')
        self.assertIsNone(
            self.authorize(
                request=request,
                inventory=[self.entry(snapshot['snapshot_id'])],
                baseline_content='Nonempty protected common baseline',
            )
        )

    def test_damaged_fixture_blob_or_wrong_bytes_from_the_host_are_refused(self):
        fixture_file = self.blobs._path(self.f.owner.brain_id, self.inventory[0]['fixture_hash'])
        fixture_file.write_text('enc:corrupt', encoding='ascii')
        with self.assertRaises(AssetUnavailable):
            self.authorize()
        with patch.object(self.blobs, 'read', return_value=b'wrong synthetic bytes'):
            with self.assertRaises(AssetUnavailable):
                self.authorize()

    def test_authorizing_is_read_only_and_never_opens_answers_or_solver_views(self):
        second_case = dict(self.request, case_id='case-2')
        with closing(self.f.rs._conn()) as connection:
            changes_before = connection.total_changes
            rows_before = table_counts(connection)
            connection.set_authorizer(
                lambda action, *rest: sqlite3.SQLITE_DENY
                if action in WRITE_ACTIONS
                else sqlite3.SQLITE_OK
            )
            no_solver = patch.object(
                IC.CaseStore, 'solver_case', side_effect=AssertionError('No solver projection')
            )
            no_answers = patch.object(
                IC.CaseStore, 'evaluator_case', side_effect=AssertionError('No answers')
            )
            with (
                no_solver,
                no_answers,
                patch.object(self.blobs, 'read', wraps=self.blobs.read) as read_spy,
            ):
                self.assertIsNone(
                    sources.authorize_case(
                        connection,
                        self.f.owner.brain_id,
                        second_case,
                        self.inventory,
                        blobs=self.blobs,
                        baseline_content='Protected baseline without full fixture bodies',
                    )
                )
            connection.set_authorizer(None)
            self.assertEqual(connection.total_changes, changes_before)
            self.assertEqual(rows_before, table_counts(connection))
            stored_case = IC.CaseStore._case(
                None,
                connection,
                self.f.owner.brain_id,
                second_case['case_set_id'],
                second_case['case_id'],
            )
            self.assertNotIn(stored_case['answer_hash'], read_hashes(read_spy))

    def test_tampered_snapshot_or_case_set_rows_are_refused(self):
        real_row = IC.CaseStore._row

        def tamper(table_name, replacements):
            def fake_row(connection, table, brain, identifier):
                found = real_row(connection, table, brain, identifier)
                if table != table_name:
                    return found
                return {**dict(found), **replacements}

            return fake_row

        snapshot_damage = (('status', 'insufficient_source'), ('manifest_hash', 'f' * 64))
        for field, damaged in snapshot_damage:
            fake_row = tamper('improvement_snapshots', {field: damaged})
            with patch.object(IC.CaseStore, '_row', side_effect=fake_row):
                with self.assertRaises((PermissionError, IM.ConflictError)):
                    self.authorize()

        empty_manifest = tamper('improvement_case_sets', {'manifest_json': '{}'})
        with patch.object(IC.CaseStore, '_row', side_effect=empty_manifest):
            with self.assertRaises(IM.ConflictError):
                self.authorize()

    def test_blob_store_argument_is_mandatory_with_no_quiet_default(self):
        owner_brain = self.f.owner.brain_id
        with closing(self.f.rs._conn()) as connection:
            with self.assertRaises(TypeError):
                sources.authorize_case(connection, owner_brain, self.request, self.inventory)
            with self.assertRaises(ValueError):
                sources.authorize_case(
                    connection, owner_brain, self.request, self.inventory, blobs=None
                )


if __name__ == '__main__':
    unittest.main()
