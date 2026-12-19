"""Host-private source snapshots, checked against real brain files.

Everything runs for real except the model: owner files sit on disk, blobs are encrypted
with a fresh key, and every write shares one SQLite transaction. Many other test files
build on HostSnapshotTests, so its attribute and helper names are part of its contract.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

# The server modules read these paths at import time, so point them at a scratch
# folder before anything from the server is imported.
TEST_ROOT = Path(tempfile.mkdtemp(prefix='hs-'))
_BOOT_PATHS = (
    ('NAOTA_STATE_DIR', 'boot-state'),
    ('BRAIN_PATH', 'boot-brain'),
    ('BRAINS_DIR', 'boot-brains'),
    ('OBSIDIAN_VAULT_PATH', 'boot-vault'),
    ('SOURCES_PATH', 'boot-sources'),
    ('NAOTA_SESSIONS_DB', 'boot-sessions.sqlite3'),
)
for _variable, _leaf in _BOOT_PATHS:
    os.environ[_variable] = str(TEST_ROOT / _leaf)

from cryptography.fernet import Fernet
from resonance_store import GoalStore, Principal
from improvement_assets import capture_source
from improvement_blobs import RevisionBlobs
from improvement_cases import CaseStore
from improvement_trial_context import ContextSource, capture_context
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_host import HostContextStore, TARGET_FIELDS
import improvement_store as IM

SKILL_TEXT = (
    b'---\nname: Owner report\ndescription: Summarize an authorized fixture.\n---\n'
    b'Retain owner rules.\n'
)
FIXTURE_BYTES = 'Private selected fixture.\r\nNguyên bản.\r\n'.encode()
FIXTURE_REF = 'brain-file:reports/source.txt'
EXPERIMENT = 'experiment-owner'
NO_CHILD_PROCESS = 'No native/auth/model calls permitted'
# Source attributes copied onto a target row when the observer re-reads it.
SOURCE_FIELDS = ('kind', 'canonical_ref', 'identity', 'source_hash', 'protected_hash', 'ownership')
# Pins every snapshot request must repeat from the host context binding.
BINDING_PINS = ('experiment_id', 'scope_hash', 'grant_hash', 'engine_config_hash', 'policy_version')


def fixture_metadata():
    return {
        'timezone': 'UTC',
        'data_period': 'synthetic-period',
        'cutoff': '2026-10-22T00:00:00+00:00',
        'schema': 'text/plain',
        'freshness_policy': 'require_current_version',
    }


def synthetic_engine(root):
    """An engine pin whose CLI path exists only on paper; nothing ever launches it."""
    pin = dict.fromkeys(('cli_version', 'sdk_version', 'profile_version'), 'synthetic')
    pin.update(
        version=1,
        provider='anthropic-cli',
        engine_id='claude-sdk',
        model='synthetic-model',
        reasoning='medium',
        cli_path=str(root / 'never-executed.exe'),
        cli_hash='a' * 64,
        profile_hash='b' * 64,
    )
    return pin


class HostSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            callable(getattr(HostContextStore, 'capture_snapshot', None)),
            'Host-private source snapshot capture is not implemented',
        )
        self.directory = tempfile.TemporaryDirectory(dir=TEST_ROOT)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.brain = self.root / 'brain'
        self.brain.mkdir()
        foreign_brain = self.root / 'other-brain'
        foreign_brain.mkdir()
        self.owner = Principal('owner', 'owner', str(self.brain))
        self.other = Principal('owner', 'owner', str(foreign_brain))

        self.database = GoalStore(self.root / 'state' / 'resonance.sqlite3')
        self.codec = Fernet(Fernet.generate_key())
        self.blobs = RevisionBlobs(self.root / 'assets', encrypt=self._seal, decrypt=self._unseal)
        self.assets = IM.ImprovementStore(self.database, self.blobs)
        self.cases = CaseStore(self.assets)

        self.skill = self.brain / 'skills' / 'report' / 'SKILL.md'
        self.skill.parent.mkdir(parents=True)
        self.skill.write_bytes(SKILL_TEXT)
        skill_source, skill_bytes = capture_source(
            self.brain, 'skill', 'report', pack_state_dir=self.root / 'packs'
        )
        self.target = self.assets.capture(
            self.owner, skill_source, skill_bytes, event_key='snapshot-test-target'
        )

        self.protected = self.brain / 'owner.md'
        self.protected.write_bytes(b'Synthetic complete owner instructions.\r\n')
        self.raw = FIXTURE_BYTES
        self.path = self.brain / 'reports' / 'source.txt'
        self.path.parent.mkdir()
        self.path.write_bytes(self.raw)
        self.ref = FIXTURE_REF
        self.metadata = fixture_metadata()
        self.provider = BrainFileFixtures({self.ref: self.metadata})
        self.surface = {'kind': 'synthetic-owner-test', 'session_id': ''}
        self.engine = synthetic_engine(self.root)

        # selected_engine reads self.engine on every call; importers swap it after setUp.
        self.host = HostContextStore(
            self.assets,
            context_capture=self.context_capture,
            selected_engine=lambda: copy.deepcopy(self.engine),
            target_observer=self.targets,
            fixture_observer=self.provider,
        )
        self.binding = self.host.create(
            self.owner,
            EXPERIMENT,
            self.surface,
            [self.target['target_id']],
            source_refs=[self.ref],
            event_key='snapshot-test-context',
        )

        self.addCleanup(patch.stopall)
        for launcher in ('subprocess.run', 'subprocess.Popen'):
            patch(launcher, side_effect=AssertionError(NO_CHILD_PROCESS)).start()

    def _seal(self, text):
        return 'enc:' + self.codec.encrypt(text.encode()).decode()

    def _unseal(self, text):
        return self.codec.decrypt(text.removeprefix('enc:').encode()).decode()

    def context_capture(self, principal, surface, targets):
        owner_file = ContextSource('owner', Path(principal.brain_id), 'owner.md')
        return capture_context([owner_file], surface=surface, complete_plan=True)

    def targets(self, principal, identifiers):
        observed = []
        for record in self.assets.targets(principal):
            if record['id'] not in identifiers:
                continue
            # Re-read the skill on disk so file drift shows up in the observed target.
            current, _ = capture_source(
                Path(principal.brain_id), 'skill', 'report', pack_state_dir=self.root / 'packs'
            )
            record.update((field, getattr(current, field)) for field in SOURCE_FIELDS)
            observed.append({field: record[field] for field in TARGET_FIELDS})
        observed.sort(key=lambda item: item['id'])
        return observed

    def capture(self, key='host-snapshot-create', **kwargs):
        return self.host.capture_snapshot(self.owner, EXPERIMENT, self.ref, event_key=key, **kwargs)

    def _open_database(self):
        return closing(self.database._conn())

    def count(self, table):
        with self._open_database() as connection:
            (total,) = connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()
        return total

    def _counts(self, *tables):
        return tuple(self.count(table) for table in tables)

    def test_real_private_snapshot_preserves_unparsed_and_binds_host_grant_without_exposure(self):
        result = self.capture()
        snapshot = self.cases.get_snapshot(self.owner, result['snapshot_id'])
        manifest = snapshot['manifest']
        self.assertEqual(manifest['grant_hash'], self.binding['grant_hash'])
        self.assertEqual(manifest['source_ref'], self.ref)
        self.assertEqual(manifest['source_version'], hashlib.sha256(self.raw).hexdigest())
        offset = datetime.fromisoformat(manifest['captured_at']).utcoffset()
        self.assertEqual(offset.total_seconds(), 0)
        for blob_field in ('source_hash', 'fixture_hash'):
            self.assertEqual(self.blobs.read(self.owner.brain_id, snapshot[blob_field]), self.raw)

        # The private text never leaves the encrypted blobs.
        private_text = self.raw.decode()
        self.assertNotIn(private_text, json.dumps(result))
        with self._open_database() as connection:
            stored = connection.execute('SELECT * FROM improvement_snapshots').fetchall()
            self.assertNotIn(private_text, str(stored))
        sealed_files = (self.root / 'assets').rglob('*.enc')
        self.assertTrue(all(item.read_bytes().startswith(b'enc:') for item in sealed_files))

        # Capturing a snapshot must not start trials, qualification or agent work.
        for untouched in (
            'improvement_qualification',
            'improvement_trials',
            'agent_calls',
            'goals',
        ):
            self.assertEqual(self.count(untouched), 0)
        self.assertFalse((self.root / 'state' / 'team.sqlite3').exists())

    def embedded_pairing(self):
        """Bind a second experiment whose protected context wraps the whole fixture."""
        wrapped = b''.join(
            (
                b'Owner prefix before selected body.\r\n',
                self.raw,
                b'Owner suffix after selected body.\r\n',
            )
        )
        self.protected.write_bytes(wrapped)
        return self.host.create(
            self.owner,
            'experiment-embedded',
            self.surface,
            [self.target['target_id']],
            source_refs=[self.ref],
            event_key='embedded-fixture-context',
        )

    def test_entire_fixture_embedded_in_larger_protected_context_is_rejected_before_publication(
        self,
    ):
        self.embedded_pairing()
        events_before = self.count('improvement_events')
        refuse_publish = AssertionError('Overlap must fail before blob publication')
        with (
            patch.object(self.blobs, 'write', side_effect=refuse_publish),
            self.assertRaisesRegex(PermissionError, 'context_overlap'),
        ):
            self.host.capture_snapshot(
                self.owner, 'experiment-embedded', self.ref, event_key='embedded-fixture-snapshot'
            )
        self.assertEqual(self.count('improvement_events'), events_before)
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_manual_component_snapshot_cannot_bypass_host_query_guard_overlap_check(self):
        pairing = self.embedded_pairing()
        entry = self.provider(self.owner, [self.ref])[0]
        captured = self.provider.capture(self.owner, self.ref, expected_entry=entry)
        manual_manifest = dict(captured['manifest'])
        manual_manifest['grant_hash'] = pairing['grant_hash']
        manual_manifest['captured_at'] = '2026-10-23T00:00:00+00:00'
        snapshot = self.cases.put_snapshot(
            self.owner,
            manual_manifest,
            captured['raw'],
            captured['fixture'],
            event_key='manual-embedded-snapshot',
        )
        holdout = {
            'id': 'private-holdout',
            'family_key': 'private-family',
            'split': 'qualification',
            'task': 'Private holdout task',
            'snapshot_ids': [snapshot['snapshot_id']],
            'answer': {'expected': 'private answer'},
            'evaluator_refs': [],
        }
        case_set = self.cases.put_case_set(
            self.owner, [holdout], 47, event_key='manual-embedded-case-set'
        )
        pins = {name: pairing[name] for name in BINDING_PINS}
        pins['case_set_hash'] = case_set['manifest_hash']
        request = {
            'case_set_id': case_set['case_set_id'],
            'case_id': 'private-holdout',
            'pins': pins,
            'baseline_context_hash': pairing['baseline_context_hash'],
            'target_generations': pairing['target_generations'],
            'engine_config': self.engine,
        }
        watched = ('improvement_case_exposures', 'improvement_qualification', 'improvement_events')
        before = self._counts(*watched)
        for guard in (self.host.context_loader, self.host.live_guard):
            with self.assertRaisesRegex(PermissionError, 'context_overlap'):
                guard(self.owner, request)
        self.assertEqual(self._counts(*watched), before)
        self.assertEqual(self.count('agent_calls'), 0)

    def test_replay_is_historical_metadata_without_recapture_or_grant_reactivation(self):
        first = self.capture()
        events_before = self.count('improvement_events')
        self.path.unlink()
        self.host.revoke(
            self.owner, EXPERIMENT, expected_generation=1, event_key='snapshot-grant-revoke'
        )
        no_reread = AssertionError('Replay cannot read raw source')
        with patch.object(BrainFileFixtures, 'capture', side_effect=no_reread):
            self.assertEqual(self.capture(), first)
        # Only the revocation added an event; the replay itself wrote nothing.
        self.assertEqual(self.count('improvement_events'), events_before + 1)
        self.assertEqual(self.host.get(self.owner, EXPERIMENT)['grant_status'], 'revoked')
        self.assertRaises(PermissionError, self.capture, 'host-snapshot-new-event')

    def test_closed_signature_cross_brain_and_unlisted_sources_are_denied(self):
        # capture_snapshot has a closed signature: callers cannot hand it raw bytes.
        self.assertRaises(TypeError, self.capture, raw=self.raw)
        denied_requests = (
            (self.other, self.ref, 'other-brain-snapshot'),
            (self.owner, 'brain-file:reports/unlisted.txt', 'unlisted-source-event'),
        )
        for principal, source_ref, key in denied_requests:
            with self.assertRaises(PermissionError):
                self.host.capture_snapshot(principal, EXPERIMENT, source_ref, event_key=key)
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_generic_provider_cannot_claim_the_host_snapshot_boundary(self):
        self.host.fixture_observer = lambda *args, **kwargs: []
        self.assertRaises((TypeError, ValueError, PermissionError), self.capture)
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_provider_capture_output_must_match_the_exact_bound_inventory(self):
        genuine = BrainFileFixtures.capture

        def tampered(change):
            def capture(provider, principal, source_ref, **kwargs):
                output = genuine(provider, principal, source_ref, **kwargs)
                manifest_edit = change.get('manifest')
                if manifest_edit is None:
                    output.update(change)
                else:
                    output['manifest'].update(manifest_edit)
                return output

            return capture

        tamperings = [
            {'raw': b'different unbound source'},
            {'fixture': b'different unbound fixture'},
            {'manifest': {'source_version': 'unlisted-version'}},
            {'manifest': {'schema': 'other-schema'}},
        ]
        for number, change in enumerate(tamperings):
            with (
                patch.object(BrainFileFixtures, 'capture', tampered(change)),
                self.assertRaises(IM.ConflictError),
            ):
                self.capture(f'mismatched-provider-capture-{number}')
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_invalid_public_snapshot_still_validates_before_schema_creation(self):
        untouched_db = GoalStore(self.root / 'cold.sqlite3')
        fresh_cases = CaseStore(IM.ImprovementStore(untouched_db, self.blobs))
        self.assertEqual(IM._schema_version(untouched_db), 0)
        with self.assertRaises(ValueError):
            fresh_cases.put_snapshot(
                self.owner, {}, self.raw, self.raw, event_key='invalid-cold-snapshot'
            )
        self.assertEqual(IM._schema_version(untouched_db), 0)

    def test_private_case_helper_requires_active_own_database_transaction(self):
        snapshot = self.cases.get_snapshot(self.owner, self.capture()['snapshot_id'])

        def store_inside(connection, key):
            self.cases._put_snapshot_in(
                connection, self.owner, snapshot['manifest'], self.raw, self.raw, event_key=key
            )

        # A plain connection has no open transaction.
        with self._open_database() as idle:
            with self.assertRaisesRegex(ValueError, 'transaction_required'):
                store_inside(idle, 'inactive-helper-test')
        # A transaction on some other database is not ours.
        foreign = GoalStore(self.root / 'foreign.sqlite3')
        with foreign._Tx(foreign) as foreign_tx:
            with self.assertRaisesRegex(ValueError, 'transaction_mismatch'):
                store_inside(foreign_tx, 'foreign-helper-test')

    def test_cold_host_snapshot_does_not_migrate_or_create_context(self):
        untouched_db = GoalStore(self.root / 'cold-host.sqlite3')
        cold_host = HostContextStore(
            IM.ImprovementStore(untouched_db, self.blobs),
            context_capture=self.context_capture,
            selected_engine=lambda: self.engine,
            target_observer=self.targets,
            fixture_observer=self.provider,
        )
        with self.assertRaises(PermissionError):
            cold_host.capture_snapshot(
                self.owner, EXPERIMENT, self.ref, event_key='cold-host-snapshot'
            )
        self.assertEqual(IM._schema_version(untouched_db), 0)

    def test_off_policy_prevents_new_snapshot(self):
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='snapshot-policy-off'
        )
        self.assertRaises(PermissionError, self.capture)
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_target_database_drift_prevents_new_snapshot(self):
        bump = 'UPDATE improvement_targets SET generation=generation+1 WHERE id=?'
        with self._open_database() as connection:
            connection.execute(bump, (self.target['target_id'],))
        self.assertRaises(IM.ConflictError, self.capture)
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def assert_blocked_without_snapshot(self):
        self.assertRaises((ValueError, PermissionError, IM.ConflictError), self.capture)
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_active_target_file_is_revalidated(self):
        self.skill.write_bytes(b'owner changed target')
        self.assert_blocked_without_snapshot()

    def test_active_protected_context_is_revalidated(self):
        self.protected.write_bytes(b'owner changed context')
        self.assert_blocked_without_snapshot()

    def test_active_selected_configuration_is_revalidated(self):
        self.engine['reasoning'] = 'high'
        self.assert_blocked_without_snapshot()

    def test_active_selected_fixture_is_revalidated(self):
        self.path.write_bytes(b'owner changed selected fixture')
        self.assert_blocked_without_snapshot()

    def test_retired_target_blocks_snapshot(self):
        self.assets.retire(
            self.owner,
            self.target['target_id'],
            expected_generation=1,
            event_key='retire-for-snapshot',
        )
        self.assert_blocked_without_snapshot()

    def test_actual_permission_change_blocks_snapshot(self):
        original_mode = stat.S_IMODE(self.path.stat().st_mode)
        self.addCleanup(self.path.chmod, original_mode)
        # Flip the owner-write bit on the selected fixture.
        self.path.chmod(original_mode ^ stat.S_IWUSR)
        self.assert_blocked_without_snapshot()

    @unittest.skipUnless(sys.platform == 'win32', 'Native DACL mutation case is Windows-specific')
    def test_actual_native_dacl_control_change_blocks_snapshot(self):
        import ctypes
        from ctypes import wintypes

        owner_group_dacl = 7  # OWNER | GROUP | DACL security information
        protected_flag = 0x1000  # SE_DACL_PROTECTED
        protected_dacl_write = 0x80000004  # PROTECTED_DACL | DACL security information

        advapi = ctypes.WinDLL('advapi32', use_last_error=True)
        read_security = advapi.GetFileSecurityW
        read_security.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        read_security.restype = wintypes.BOOL
        set_control = advapi.SetSecurityDescriptorControl
        set_control.argtypes = [wintypes.LPVOID, wintypes.WORD, wintypes.WORD]
        set_control.restype = wintypes.BOOL
        write_security = advapi.SetFileSecurityW
        write_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
        write_security.restype = wintypes.BOOL

        target = str(self.path)
        size = wintypes.DWORD()
        # First call only reports how large the descriptor buffer must be.
        read_security(target, owner_group_dacl, None, 0, ctypes.byref(size))
        descriptor = ctypes.create_string_buffer(size.value)
        self.assertTrue(
            read_security(target, owner_group_dacl, descriptor, size.value, ctypes.byref(size))
        )
        # Mark the scratch file's own DACL as protected while keeping every access entry.
        # Only this fixture changes; its parent folders are never touched.
        self.assertTrue(set_control(descriptor, protected_flag, protected_flag))
        self.assertTrue(write_security(target, protected_dacl_write, descriptor))
        self.assert_blocked_without_snapshot()

    def test_revocation_between_provider_capture_and_writer_lock_blocks_snapshot(self):
        genuine = BrainFileFixtures.capture

        def capture_then_revoke(provider, principal, source_ref, **kwargs):
            output = genuine(provider, principal, source_ref, **kwargs)
            self.host.revoke(
                self.owner, EXPERIMENT, expected_generation=1, event_key='during-capture-revoke'
            )
            return output

        with (
            patch.object(BrainFileFixtures, 'capture', capture_then_revoke),
            self.assertRaises(PermissionError),
        ):
            self.capture()
        self.assertEqual(self.count('improvement_snapshots'), 0)

    def test_source_edit_during_blob_publication_rolls_back_snapshot_and_signals(self):
        genuine_write = self.blobs.write

        def write_then_edit_source(brain, raw):
            stored = genuine_write(brain, raw)
            if raw == self.raw:
                self.path.write_bytes(b'source changed while encrypted blob was published')
            return stored

        events_before = self.count('improvement_events')
        with (
            patch.object(self.blobs, 'write', side_effect=write_then_edit_source),
            self.assertRaises(IM.ConflictError),
        ):
            self.capture()
        self.assertEqual(self.count('improvement_snapshots'), 0)
        self.assertEqual(self.count('improvement_events'), events_before)

    def test_host_signal_failure_rolls_back_inner_snapshot_and_inner_signal(self):
        genuine_event = self.assets._event

        def event_or_fail(connection, principal, key, operation, payload, result):
            if operation != 'trial_snapshot_capture':
                return genuine_event(connection, principal, key, operation, payload, result)
            raise OSError('synthetic event storage unavailable')

        events_before = self.count('improvement_events')
        with (
            patch.object(self.assets, '_event', side_effect=event_or_fail),
            self.assertRaises(OSError),
        ):
            self.capture()
        self.assertEqual(self.count('improvement_snapshots'), 0)
        self.assertEqual(self.count('improvement_events'), events_before)
        # Nothing half-written blocks a clean retry.
        self.assertEqual(self.capture()['status'], 'sufficient')

    def test_concurrent_same_signal_commits_one_snapshot_and_identical_timestamp(self):
        both_captured = threading.Barrier(2)
        genuine = BrainFileFixtures.capture

        def capture_in_step(provider, principal, source_ref, **kwargs):
            output = genuine(provider, principal, source_ref, **kwargs)
            both_captured.wait(timeout=5)
            return output

        with (
            patch.object(BrainFileFixtures, 'capture', capture_in_step),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            first, second = workers.map(lambda _: self.capture(), range(2))
        self.assertEqual(first, second)
        self.assertEqual(self.count('improvement_snapshots'), 1)
        self.assertEqual(self.capture(), first)

    def test_revocation_waits_for_atomic_snapshot_commit_and_never_reenables_grant(self):
        blob_written = threading.Event()
        revoke_started = threading.Event()
        genuine_write = self.blobs.write

        def write_and_hold(brain, raw):
            stored = genuine_write(brain, raw)
            if raw == self.raw and not blob_written.is_set():
                blob_written.set()
                self.assertTrue(revoke_started.wait(5))
            return stored

        def revoke_mid_capture():
            self.assertTrue(blob_written.wait(5))
            revoke_started.set()
            return self.host.revoke(
                self.owner, EXPERIMENT, expected_generation=1, event_key='concurrent-revoke'
            )

        with (
            patch.object(self.blobs, 'write', side_effect=write_and_hold),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            pending = workers.submit(revoke_mid_capture)
            snapshot = self.capture()
            revoked = pending.result(timeout=5)
        self.assertEqual(revoked['grant_status'], 'revoked')
        self.assertEqual(self.count('improvement_snapshots'), 1)
        self.assertEqual(self.capture(), snapshot)
        with self._open_database() as connection:
            cursor = connection.execute('SELECT operation FROM improvement_events ORDER BY id')
            operations = [operation for (operation,) in cursor]
        self.assertLess(
            operations.index('trial_snapshot_capture'), operations.index('trial_context_revoke')
        )

    def test_same_signal_cannot_capture_a_different_experiment_or_source(self):
        self.capture()
        with self.assertRaises(IM.ConflictError):
            self.host.capture_snapshot(
                self.owner,
                EXPERIMENT,
                'brain-file:reports/different.txt',
                event_key='host-snapshot-create',
            )
        self.assertEqual(self.count('improvement_snapshots'), 1)


if __name__ == '__main__':
    unittest.main()
