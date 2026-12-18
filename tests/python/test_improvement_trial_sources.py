"""Host source inventories authorized against a real immutable case database.

A case may run only if the host lists exactly the snapshot sources the case
pins, with matching hashes and a single permission each. The inventories here
are synthetic host data; the case store is real SQLite. No provider is reached.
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

# Snapshot manifest fields copied straight into an inventory entry.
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
FORBIDDEN_EXTRA_FIELDS = (
    'snapshot_id',
    'manifest_hash',
    'grant_hash',
    'credentials',
    'access_token',
)
UNTOUCHED_TABLES = (
    'improvement_case_exposures',
    'improvement_qualification',
    'improvement_qualification_claims',
    'improvement_events',
)
WRITE_ACTIONS = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}


def invalid_entry_values():
    """(field, value) pairs that each make a single inventory entry invalid."""
    pairs = [
        (field, value)
        for field in ('identity', 'source_hash', 'fixture_hash')
        for value in ('', 'A' * 64, 'g' * 64, False, None)
    ]
    pairs += [('permission_id', value) for value in ('', ' ', None, 3)]
    pairs += [('permission_version', value) for value in (True, False, 0, -1, 1.0, '1', None)]
    pairs += [('sufficient_source', value) for value in (False, 1, 'true', None)]
    pairs += [('freshness_policy', value) for value in ('current', '', None, 1)]
    pairs += [
        ('timezone', 'not/a/timezone'),
        ('cutoff', '2026-09-01'),
        ('cutoff', 'yesterday'),
        ('source_ref', ''),
        ('source_version', ''),
        ('schema', {}),
        ('redaction', ''),
        ('data_period', ''),
    ]
    return pairs


class OriginAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(sources, 'Host source authorization primitive is not implemented')
        self.f = fixtures.ImprovementCaseTests()
        self.f.setUp()
        # Base64 stands in for encryption so no real key store is touched. It
        # proves nothing about cryptography, only that blobs go through a codec.
        self.blobs = RevisionBlobs(
            self.f.root / 'synthetic-sealed',
            encrypt=lambda text: 'enc:' + base64.b64encode(text.encode()).decode(),
            decrypt=lambda text: base64.b64decode(text[4:]).decode(),
        )
        self.f.assets.blobs = self.f.cases.blobs = self.blobs
        self.case_set, self.cases = self.f.case_set()
        self.request = {
            'case_set_id': self.case_set['case_set_id'],
            'case_id': 'case-1',
            'pins': {
                'case_set_hash': self.case_set['manifest_hash'],
                'grant_hash': fixtures.digest('grant-a'),
            },
        }
        self.inventory = [
            self.entry(case['snapshot_ids'][0], index) for index, case in enumerate(self.cases)
        ]

    def entry(self, snapshot_id, index=0):
        """A host inventory entry that exactly describes one stored snapshot."""
        snapshot = self.f.cases.get_snapshot(self.f.owner, snapshot_id)
        described = {key: snapshot['manifest'][key] for key in MANIFEST_FIELDS}
        return {
            **described,
            'identity': fixtures.digest('host-source-incarnation-' + str(index)),
            'source_hash': snapshot['source_hash'],
            'fixture_hash': snapshot['fixture_hash'],
            'permission_id': 'host-authorized-source-' + str(index),
            'permission_version': 1,
            'freshness_policy': 'snapshot_version',
        }

    def authorize(
        self, *, brain=None, request=None, inventory=None, blobs=None, baseline_content=None
    ):
        with closing(self.f.rs._conn()) as conn:
            return sources.authorize_case(
                conn,
                brain or self.f.owner.brain_id,
                self.request if request is None else request,
                self.inventory if inventory is None else inventory,
                blobs=self.blobs if blobs is None else blobs,
                baseline_content=baseline_content,
            )

    def single_entry_with(self, field, value):
        inventory = copy.deepcopy(self.inventory[:1])
        inventory[0][field] = value
        return inventory

    def inventory_with(self, field, value):
        inventory = copy.deepcopy(self.inventory)
        inventory[0][field] = value
        return inventory

    def request_with(self, field, value):
        request = copy.deepcopy(self.request)
        request[field] = value
        return request

    def request_with_pin(self, pin, value):
        request = copy.deepcopy(self.request)
        request['pins'][pin] = value
        return request

    def one_case_set(self, snapshot, case_id, event_key):
        """Store a one-case set over the given snapshot; return its request and inventory."""
        case = {**self.cases[0], 'id': case_id, 'snapshot_ids': [snapshot['snapshot_id']]}
        case_set = self.f.cases.put_case_set(self.f.owner, [case], 43, event_key=event_key)
        request = {
            'case_set_id': case_set['case_set_id'],
            'case_id': case_id,
            'pins': {**self.request['pins'], 'case_set_hash': case_set['manifest_hash']},
        }
        return request, [self.entry(snapshot['snapshot_id'])]

    # Inventory validation ------------------------------------------------------

    def test_inventory_is_closed_canonical_sorted_and_detached_from_caller(self):
        reversed_inventory = list(reversed(self.inventory))
        expected = sorted(copy.deepcopy(reversed_inventory), key=IM._json)
        validated = sources.validate_inventory(reversed_inventory)
        self.assertEqual(validated, expected)
        self.assertEqual(sources.validate_inventory(validated), validated)
        reversed_inventory[0]['source_ref'] = 'caller changed metadata'
        self.assertEqual(validated, expected)
        self.assertEqual(sources.validate_inventory([]), [])

    def test_inventory_rejects_missing_extra_circular_and_credential_fields(self):
        for field in self.inventory[0]:
            inventory = copy.deepcopy(self.inventory[:1])
            inventory[0].pop(field)
            with self.subTest(missing=field), self.assertRaises(ValueError):
                sources.validate_inventory(inventory)
        for field in FORBIDDEN_EXTRA_FIELDS:
            inventory = self.single_entry_with(field, 'synthetic-never-output-this')
            with self.subTest(extra=field), self.assertRaises(ValueError):
                sources.validate_inventory(inventory)

    def test_credential_bearing_metadata_is_rejected_without_echoing_the_credential(self):
        credential = 'api_key=sk-' + 'x' * 40
        for field in ('source_ref', 'permission_id'):
            inventory = self.single_entry_with(field, 'synthetic-host-ref?' + credential)
            with self.subTest(field=field):
                with self.assertRaises(ValueError) as caught:
                    sources.validate_inventory(inventory)
                self.assertNotIn(credential, str(caught.exception))

    def test_inventory_rejects_invalid_hashes_permission_and_snapshot_metadata(self):
        for field, value in invalid_entry_values():
            inventory = self.single_entry_with(field, value)
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                sources.validate_inventory(inventory)

    def test_inventory_rejects_nonlists_nonfinite_values_and_duplicate_entries(self):
        for inventory in (None, {}, '[]', [1], [self.inventory[0], self.inventory[0]]):
            with self.assertRaises(ValueError):
                sources.validate_inventory(inventory)
        with self.assertRaises(ValueError):
            sources.validate_inventory(self.single_entry_with('permission_version', float('nan')))

    # Authorizing a case ----------------------------------------------------------

    def test_exact_matching_sources_authorize_without_returning_content(self):
        with patch.object(self.blobs, 'read', wraps=self.blobs.read) as read:
            self.assertIsNone(self.authorize())
        self.assertEqual(
            {call.args[1] for call in read.call_args_list},
            {self.inventory[0]['source_hash'], self.inventory[0]['fixture_hash']},
        )
        self.assertTrue(all(call.args[0] == self.f.owner.brain_id for call in read.call_args_list))

    def test_both_freshness_policies_match_capture_without_claiming_live_permission(self):
        for policy in ('snapshot_version', 'require_current_version'):
            self.assertIsNone(
                self.authorize(inventory=self.inventory_with('freshness_policy', policy))
            )

    def test_foreign_brain_missing_case_and_wrong_case_set_hash_are_rejected(self):
        with self.assertRaises(PermissionError):
            self.authorize(brain=self.f.other.brain_id)
        for field, value in (('case_id', 'absent-case'), ('case_set_id', 'absent-case-set')):
            with self.assertRaises(PermissionError):
                self.authorize(request=self.request_with(field, value))
        with self.assertRaises(IM.ConflictError):
            self.authorize(request=self.request_with_pin('case_set_hash', 'f' * 64))

    def test_same_grant_does_not_authorize_different_source_fixture_ref_version_or_redaction(self):
        different_values = {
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
        for field, value in different_values.items():
            with self.subTest(field=field), self.assertRaises(PermissionError):
                self.authorize(inventory=self.inventory_with(field, value))
        with self.assertRaises(PermissionError):
            self.authorize(inventory=[])

    def test_another_valid_case_with_same_grant_requires_its_own_exact_membership(self):
        with self.assertRaises(PermissionError):
            self.authorize(
                request={**self.request, 'case_id': 'case-2'}, inventory=self.inventory[:1]
            )

    def test_ambiguous_matching_permissions_are_rejected(self):
        second_permission = {
            **self.inventory[0],
            'permission_id': 'other-valid-host-permission',
            'permission_version': 2,
            'identity': 'e' * 64,
        }
        with self.assertRaises(PermissionError):
            self.authorize(inventory=[*self.inventory, second_permission])

    def test_snapshot_grant_must_match_request_even_when_inventory_matches(self):
        with self.assertRaises(PermissionError):
            self.authorize(request=self.request_with_pin('grant_hash', 'd' * 64))

    # Blob bodies -----------------------------------------------------------------

    def test_redacted_source_requires_both_raw_and_fixture_blobs(self):
        snapshot = self.f.snapshot(
            9,
            raw=b'synthetic raw CRLF\r\n',
            fixture=b'synthetic redacted\r\n',
            redaction='host-reviewed',
        )
        request, inventory = self.one_case_set(snapshot, 'redacted', 'redacted-set')
        with patch.object(self.blobs, 'read', wraps=self.blobs.read) as read:
            self.authorize(request=request, inventory=inventory)
        self.assertEqual(
            {call.args[1] for call in read.call_args_list},
            {snapshot['source_hash'], snapshot['fixture_hash']},
        )
        self.blobs._path(self.f.owner.brain_id, snapshot['source_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            self.authorize(request=request, inventory=inventory)

    def test_exact_nonempty_raw_or_redacted_body_inside_common_baseline_is_rejected(self):
        raw, fixture = b'private raw source\r\n', b'redacted solver fixture\r\n'
        snapshot = self.f.snapshot(12, raw=raw, fixture=fixture, redaction='host-reviewed')
        request, inventory = self.one_case_set(snapshot, 'embedded', 'embedded-fixture-set')
        for body in (raw, fixture):
            with self.assertRaisesRegex(PermissionError, 'context_overlap'):
                self.authorize(
                    request=request,
                    inventory=inventory,
                    baseline_content='Owner prefix\n' + body.decode() + 'Owner suffix\n',
                )
        # Matching is exact on the whole body bytes by design. Nothing partial or
        # semantic is claimed, so the same text with LF instead of CRLF passes.
        lf_only = raw.decode().replace('\r\n', '\n') + fixture.decode().replace('\r\n', '\n')
        self.assertIsNone(
            self.authorize(request=request, inventory=inventory, baseline_content=lf_only)
        )

    def test_empty_body_does_not_match_every_common_baseline(self):
        snapshot = self.f.snapshot(13, raw=b'', fixture=b'')
        request, inventory = self.one_case_set(snapshot, 'empty', 'empty-fixture-set')
        self.assertIsNone(
            self.authorize(
                request=request,
                inventory=inventory,
                baseline_content='Nonempty protected common baseline',
            )
        )

    def test_corrupted_or_missing_fixture_and_incorrect_host_blob_bytes_are_rejected(self):
        fixture_blob = self.blobs._path(self.f.owner.brain_id, self.inventory[0]['fixture_hash'])
        fixture_blob.write_text('enc:corrupt', encoding='ascii')
        with self.assertRaises(AssetUnavailable):
            self.authorize()
        with patch.object(self.blobs, 'read', return_value=b'wrong synthetic bytes'):
            with self.assertRaises(AssetUnavailable):
                self.authorize()

    def test_required_blob_dependency_has_no_default_or_silent_bypass(self):
        with closing(self.f.rs._conn()) as conn:
            with self.assertRaises(TypeError):
                sources.authorize_case(conn, self.f.owner.brain_id, self.request, self.inventory)
            with self.assertRaises(ValueError):
                sources.authorize_case(
                    conn, self.f.owner.brain_id, self.request, self.inventory, blobs=None
                )

    # Side effects and stored-row tampering --------------------------------------

    def test_qualification_check_reads_no_answer_or_solver_projection_and_writes_nothing(self):
        request = {**self.request, 'case_id': 'case-2'}
        with closing(self.f.rs._conn()) as conn:

            def table_counts():
                return {
                    table: conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                    for table in UNTOUCHED_TABLES
                }

            changes_before = conn.total_changes
            counts_before = table_counts()
            # SQLite itself refuses any write for the duration of the check.
            conn.set_authorizer(
                lambda action, *args: (
                    sqlite3.SQLITE_DENY if action in WRITE_ACTIONS else sqlite3.SQLITE_OK
                )
            )
            with (
                patch.object(
                    IC.CaseStore, 'solver_case', side_effect=AssertionError('No solver projection')
                ),
                patch.object(
                    IC.CaseStore, 'evaluator_case', side_effect=AssertionError('No answers')
                ),
                patch.object(self.blobs, 'read', wraps=self.blobs.read) as read,
            ):
                self.assertIsNone(
                    sources.authorize_case(
                        conn,
                        self.f.owner.brain_id,
                        request,
                        self.inventory,
                        blobs=self.blobs,
                        baseline_content='Protected baseline without full fixture bodies',
                    )
                )
            conn.set_authorizer(None)
            self.assertEqual(conn.total_changes, changes_before)
            self.assertEqual(counts_before, table_counts())
            case = IC.CaseStore._case(
                None, conn, self.f.owner.brain_id, request['case_set_id'], request['case_id']
            )
            self.assertNotIn(case['answer_hash'], {call.args[1] for call in read.call_args_list})

    def test_corrupt_snapshot_status_manifest_hash_and_case_set_identity_are_rejected(self):
        real_row = IC.CaseStore._row

        def row_overriding(table_name, override):
            def read_row(connection, table, brain, identifier):
                row = real_row(connection, table, brain, identifier)
                return {**dict(row), **override} if table == table_name else row

            return read_row

        for field, value in (('status', 'insufficient_source'), ('manifest_hash', 'f' * 64)):
            corrupt_snapshot = row_overriding('improvement_snapshots', {field: value})
            with patch.object(IC.CaseStore, '_row', side_effect=corrupt_snapshot):
                with self.assertRaises((PermissionError, IM.ConflictError)):
                    self.authorize()

        corrupt_case_set = row_overriding('improvement_case_sets', {'manifest_json': '{}'})
        with patch.object(IC.CaseStore, '_row', side_effect=corrupt_case_set):
            with self.assertRaises(IM.ConflictError):
                self.authorize()


if __name__ == '__main__':
    unittest.main()
