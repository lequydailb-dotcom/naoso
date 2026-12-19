"""Cold context records: read and revoke a host context straight from the store.

The dashboard opens these records before any of the heavy trial code is loaded. They therefore
must not build the host, must not capture sources, must not call an engine and must never create
a file that was not already there.
"""

from _paths import ROOT, SERVER  # noqa: F401

import gc
import hashlib
import importlib.util
import sqlite3
import unittest
from unittest.mock import patch

import improvement_store as IM
import test_improvement_trial_host as fixtures
from improvement_blobs import RevisionBlobs
from resonance_store import Principal

RECORDS_MODULE = 'improvement_trial_records'
records = (
    importlib.import_module(RECORDS_MODULE) if importlib.util.find_spec(RECORDS_MODULE) else None
)

EXPERIMENT = 'experiment-host'
REVOKE_EVENT = 'cold-revoke-event'


def fingerprint_tree(folder):
    """Map every file under `folder` to the sha256 of its bytes."""
    fingerprints = {}
    for entry in folder.rglob('*'):
        if entry.is_file():
            fingerprints[entry] = hashlib.sha256(entry.read_bytes()).hexdigest()
    return fingerprints


def ignoring_sqlite_shm(fingerprints):
    return {
        entry: value for entry, value in fingerprints.items() if not entry.name.endswith('-shm')
    }


def host_store_must_not(method, reason):
    """Make one HostContextStore method blow up, proving the records never go through it."""
    return patch.object(fixtures.HOST.HostContextStore, method, side_effect=AssertionError(reason))


class ContextRecordTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(records, 'Dependency-free context records are missing')
        host_case = fixtures.HostContextTests()
        host_case.setUp()
        self.addCleanup(host_case.doCleanups)
        self.host_case = host_case
        self.created = host_case.create()
        scratch = host_case.f
        self.owner, self.assets, self.root = scratch.owner, scratch.assets, scratch.root

    def _records(self, store=None):
        return records.HostContextRecords(self.assets if store is None else store)

    def _revoke(self, context_records, principal, event_key):
        return context_records.revoke(
            principal, EXPERIMENT, expected_generation=1, event_key=event_key
        )

    def _pin_wal_files(self):
        """Keep SQLite's WAL and SHM files alive for the length of the test.

        The host fixture leaves connections caught in reference cycles. If the garbage collector
        happened to close the last of them while we compare file hashes, SQLite would checkpoint
        the WAL into the main database and a pure read would look like a write; that made CI fail
        once on unchanged code. Collecting up front and keeping one ordinary connection open
        avoids the checkpoint altogether.
        """
        gc.collect()
        keeper = sqlite3.connect(self.assets.store.path)
        self.addCleanup(keeper.close)
        keeper.execute('SELECT count(*) FROM sqlite_master').fetchone()

    def test_cold_read_matches_creation_and_changes_no_bytes(self):
        self._pin_wal_files()
        files_before = fingerprint_tree(self.root)
        cold = IM.read_existing(self.assets.store.path, self.assets.blobs)
        no_wiring = host_store_must_not('__init__', 'No host wiring')
        no_capture = host_store_must_not('_observe', 'No source capture')
        with no_wiring, no_capture:
            fetched = self._records(cold).get(self.owner, EXPERIMENT)
        self.assertEqual(fetched, self.created)

        files_after = fingerprint_tree(self.root)
        self.assertEqual(set(files_after), set(files_before))
        # Only the SHM file that was already there may change while readers coordinate; the
        # database, its WAL and every encrypted blob stay byte for byte the same.
        self.assertEqual(ignoring_sqlite_shm(files_after), ignoring_sqlite_shm(files_before))

    def test_absent_database_is_left_absent(self):
        nowhere = self.root / 'absent'
        blobs = RevisionBlobs(nowhere / 'blobs')
        self.assertIsNone(IM.read_existing(nowhere / 'resonance.sqlite3', blobs))
        self.assertFalse(nowhere.exists())

    def test_revoke_needs_no_sources_keeps_the_hash_and_replays_safely(self):
        context_records = self._records()
        with host_store_must_not('_observe', 'No capture'):
            revoked = self._revoke(context_records, self.owner, REVOKE_EVENT)
            self.assertEqual(revoked['grant_status'], 'revoked')
            self.assertEqual(revoked['generation'], 2)
            self.assertEqual(
                revoked['baseline_context_hash'], self.created['baseline_context_hash']
            )
            # Sending the very same event again hands back the stored record, not a second revoke.
            replay = self._revoke(context_records, self.owner, REVOKE_EVENT)
            self.assertEqual(replay, revoked)
            self.assertEqual(context_records.get(self.owner, EXPERIMENT), revoked)
        with self.assertRaises(IM.ConflictError):
            self._revoke(context_records, self.owner, 'cold-other-event')
        with self.assets.store._conn() as connection:
            (calls,) = connection.execute('SELECT COUNT(*) FROM agent_calls').fetchone()
            self.assertEqual(calls, 0)

    def test_other_brain_and_same_brain_agent_are_turned_away(self):
        context_records = self._records()
        outsiders = (self.host_case.f.other, Principal('agent', 'agent', self.owner.brain_id))
        attempts = (
            lambda who: context_records.get(who, EXPERIMENT),
            lambda who: self._revoke(context_records, who, 'cold-denied-event'),
        )
        for outsider in outsiders:
            for attempt in attempts:
                with self.subTest(principal=outsider), self.assertRaises(PermissionError):
                    attempt(outsider)

    def test_damaged_private_binding_yields_nothing_partial(self):
        with patch.object(self.assets.blobs, 'read', return_value=b'untrusted'):
            with self.assertRaises(IM.AssetUnavailable):
                self._records().get(self.owner, EXPERIMENT)


if __name__ == '__main__':
    unittest.main()
