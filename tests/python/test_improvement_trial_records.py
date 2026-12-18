"""Host context records read and revoke cold, with no native engine, SQL context or prompt.

These records are what the dashboard reads before any heavy trial machinery is loaded, so they
must work straight from the store and never touch source capture or create files.
"""

from _paths import ROOT, SERVER  # noqa: F401

import gc
import importlib.util
import hashlib
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import test_improvement_trial_host as fixtures
import improvement_store as IM
from improvement_blobs import RevisionBlobs
from resonance_store import Principal

if importlib.util.find_spec('improvement_trial_records'):
    import improvement_trial_records as records
else:
    records = None

EXPERIMENT = 'experiment-host'
REVOKE_EVENT = 'cold-revoke-event'


def _file_digests(root):
    return {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob('*')
        if path.is_file()
    }


def _without_shm(digests):
    return {path: digest for path, digest in digests.items() if not path.name.endswith('-shm')}


def _forbid(attribute, message):
    return patch.object(
        fixtures.HOST.HostContextStore, attribute, side_effect=AssertionError(message)
    )


class ContextRecordTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(records, 'Dependency-free context records are missing')
        self.host_case = fixtures.HostContextTests()
        self.host_case.setUp()
        self.addCleanup(self.host_case.doCleanups)
        self.created = self.host_case.create()
        self.owner = self.host_case.f.owner
        self.assets = self.host_case.f.assets
        self.root = self.host_case.f.root

    def _revoke(self, context_records, principal, event_key):
        return context_records.revoke(
            principal, EXPERIMENT, expected_generation=1, event_key=event_key
        )

    def test_cold_existing_reader_returns_exact_metadata_without_observers_or_writes(self):
        # The fixture leaves SQLite connections stuck in reference cycles. Should the collector free
        # them mid-measurement, the last one checkpoints the WAL into the main file and the read
        # looks like a write (this once broke CI on code that passed the day before). So collect
        # first, then hold one plain connection open for the whole window: the WAL and SHM the
        # reader relies on stay present and nothing gets checkpointed.
        gc.collect()
        holder = sqlite3.connect(self.assets.store.path)
        self.addCleanup(holder.close)
        holder.execute('SELECT count(*) FROM sqlite_master').fetchone()

        before = _file_digests(self.root)
        existing = IM.read_existing(self.assets.store.path, self.assets.blobs)
        with _forbid('__init__', 'No host wiring'), _forbid('_observe', 'No source capture'):
            loaded = records.HostContextRecords(existing).get(self.owner, EXPERIMENT)
        self.assertEqual(loaded, self.created)

        after = _file_digests(self.root)
        self.assertEqual(set(after), set(before))
        # Readers may coordinate through the SHM file that already exists; every other byte, the
        # database, the WAL and the encrypted blobs, must be untouched.
        self.assertEqual(_without_shm(after), _without_shm(before))

    def test_missing_database_is_not_created_by_get_or_revoke(self):
        missing_dir = self.root / 'absent'
        existing = IM.read_existing(
            missing_dir / 'resonance.sqlite3', RevisionBlobs(missing_dir / 'blobs')
        )
        self.assertIsNone(existing)
        self.assertFalse(missing_dir.exists())

    def test_revoke_works_without_sources_and_preserves_context_and_idempotency(self):
        context_records = records.HostContextRecords(self.assets)
        with _forbid('_observe', 'No capture'):
            revoked = self._revoke(context_records, self.owner, REVOKE_EVENT)
            self.assertEqual(revoked['grant_status'], 'revoked')
            self.assertEqual(revoked['generation'], 2)
            self.assertEqual(
                revoked['baseline_context_hash'], self.created['baseline_context_hash']
            )
            # Replaying the same event returns the same record instead of revoking twice.
            self.assertEqual(self._revoke(context_records, self.owner, REVOKE_EVENT), revoked)
            self.assertEqual(context_records.get(self.owner, EXPERIMENT), revoked)
        with self.assertRaises(IM.ConflictError):
            self._revoke(context_records, self.owner, 'cold-other-event')
        with self.assets.store._conn() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM agent_calls').fetchone()[0], 0)

    def test_cross_brain_and_non_owner_cannot_read_or_revoke(self):
        context_records = records.HostContextRecords(self.assets)
        same_brain_agent = Principal('agent', 'agent', self.owner.brain_id)
        for principal in (self.host_case.f.other, same_brain_agent):
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                context_records.get(principal, EXPERIMENT)
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                self._revoke(context_records, principal, 'cold-denied-event')

    def test_corrupt_private_binding_never_returns_partial_metadata(self):
        with patch.object(self.assets.blobs, 'read', return_value=b'untrusted'):
            with self.assertRaises(IM.AssetUnavailable):
                records.HostContextRecords(self.assets).get(self.owner, EXPERIMENT)


if __name__ == '__main__':
    unittest.main()
