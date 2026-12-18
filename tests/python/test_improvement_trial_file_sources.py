"""Owner brain files as trial fixtures, read from a real scratch brain.

The provider lists metadata first (hashes, identity, permission) and hands out
bytes only on capture, checked against a frozen inventory entry. Nothing here
touches a connector, a model, a shell or a real credential.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from resonance_store import Principal
import improvement_store as IM

if importlib.util.find_spec('improvement_trial_file_sources'):
    import improvement_trial_file_sources as files
else:
    files = None

INPUT_BYTES = 'Owner selected UTF-8 input\r\nDữ liệu nguyên vẹn.\r\n'.encode()
INPUT_REF = 'brain-file:reports/input.txt'
SECOND_REF = 'brain-file:reports/second.txt'
SECOND_BYTES = b'second authorized source'
DENIED = (PermissionError, ValueError)
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# Relative paths that are unsafe, hidden or likely secret; each must be refused unread.
REFUSED_PATHS = (
    '../outside.txt',
    '/outside.txt',
    'reports\\input.txt',
    'reports/../input.txt',
    'C:/input.txt',
    'reports//input.txt',
    '.git/config',
    '.claude/settings.json',
    '.agents/SKILL.md',
    'state/settings.json',
    '.env',
    'reports/.env.local',
    'credentials.json',
    'settings.json',
    'private.pem',
    'auth/token.json',
    'reports/CON.txt',
    'reports/input.txt:stream',
)

# Fields only the provider may compute; a caller supplying them is refused.
PROVIDER_ONLY_FIELDS = (
    'root',
    'source_hash',
    'identity',
    'permission_id',
    'permission_version',
    'grant_hash',
)


class ReparseStat:
    """A real stat result that also claims to be a Windows reparse point."""

    st_file_attributes = FILE_ATTRIBUTE_REPARSE_POINT

    def __init__(self, real):
        self.real = real

    def __getattr__(self, name):
        return getattr(self.real, name)


class BrainFileHarnessTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(files, 'Concrete owner brain file source provider is not implemented')
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'brain'
        self.root.mkdir()
        (self.root / 'reports').mkdir()
        self.path = self.root / 'reports' / 'input.txt'
        self.raw = INPUT_BYTES
        self.path.write_bytes(self.raw)
        self.ref = INPUT_REF
        self.owner = Principal('owner', 'owner', str(self.root))
        self.metadata = {
            'timezone': 'Asia/Ho_Chi_Minh',
            'data_period': '2026-09',
            'cutoff': '2026-09-30T23:59:59+07:00',
            'schema': 'text/plain',
            'freshness_policy': 'require_current_version',
        }
        self.provider = files.BrainFileFixtures({self.ref: self.metadata})

    def observe(self, *, provider=None, owner=None, refs=None, frozen=None):
        provider = provider or self.provider
        refs = [self.ref] if refs is None else refs
        return provider(owner or self.owner, refs, frozen_inventory=frozen)

    def two_file_provider(self):
        """A provider over input.txt and second.txt, plus its first inventory."""
        self.path.with_name('second.txt').write_bytes(SECOND_BYTES)
        provider = files.BrainFileFixtures({self.ref: self.metadata, SECOND_REF: self.metadata})
        refs = [self.ref, SECOND_REF]
        return provider, refs, provider(self.owner, refs)

    # Inventory and capture ----------------------------------------------------

    def test_inventory_is_only_metadata_and_current_content_is_lossless(self):
        inventory = self.observe()
        self.assertEqual(len(inventory), 1)
        entry = inventory[0]
        content_hash = hashlib.sha256(self.raw).hexdigest()
        self.assertEqual(entry['source_version'], content_hash)
        self.assertEqual(
            (entry['source_hash'], entry['fixture_hash']), (content_hash, content_hash)
        )
        self.assertEqual(entry['redaction'], 'none')
        self.assertIs(entry['sufficient_source'], True)
        self.assertEqual(len(entry['identity']), 64)
        self.assertEqual(len(entry['permission_id']), 64)
        self.assertIs(type(entry['permission_version']), int)
        self.assertGreater(entry['permission_version'], 0)
        self.assertNotIn(self.raw.decode(), str(inventory))
        captured = self.provider.capture(self.owner, self.ref, expected_entry=entry)
        self.assertEqual(set(captured), {'raw', 'fixture', 'manifest'})
        self.assertEqual(captured['raw'], self.raw)
        self.assertEqual(captured['fixture'], self.raw)
        manifest = captured['manifest']
        self.assertNotIn('grant_hash', manifest)
        self.assertNotIn('captured_at', manifest)
        self.assertEqual(manifest['freshness'], 'current')
        self.assertEqual(manifest['source_version'], content_hash)

    def test_frozen_revalidation_needs_no_initial_metadata_and_never_resnapshots(self):
        inventory = self.observe()
        bare_provider = files.BrainFileFixtures()
        self.assertEqual(self.observe(provider=bare_provider, frozen=inventory), inventory)
        self.assertEqual(
            bare_provider.capture(self.owner, self.ref, expected_entry=inventory[0])['raw'],
            self.raw,
        )
        self.path.write_bytes(b'owner edited current input')
        with self.assertRaises(IM.ConflictError):
            self.observe(provider=bare_provider, frozen=inventory)
        with self.assertRaises(IM.ConflictError):
            bare_provider.capture(self.owner, self.ref, expected_entry=inventory[0])

    def test_capture_rejects_any_changed_expected_entry_and_does_not_return_unpinned_bytes(self):
        entry = self.observe()[0]
        tampered_fields = (
            ('source_ref', 'brain-file:other.txt'),
            ('source_hash', 'f' * 64),
            ('identity', 'e' * 64),
            ('permission_id', 'a' * 64),
            ('permission_version', entry['permission_version'] + 1),
            ('schema', 'other-schema'),
            ('redaction', 'changed'),
            ('freshness_policy', 'snapshot_version'),
        )
        for field, value in tampered_fields:
            with (
                self.subTest(field=field),
                self.assertRaises((IM.ConflictError, ValueError, PermissionError)),
            ):
                self.provider.capture(self.owner, self.ref, expected_entry={**entry, field: value})

    def test_initial_metadata_is_detached_and_frozen_scope_must_match_refs_exactly(self):
        self.metadata['schema'] = 'caller-mutated'
        self.assertEqual(self.observe()[0]['schema'], 'text/plain')
        inventory = self.observe()
        mismatches = (
            ([], inventory),
            ([self.ref, self.ref], inventory),
            ([self.ref], []),
            (['brain-file:other.txt'], inventory),
            ([self.ref], [*inventory, {**inventory[0], 'identity': 'f' * 64}]),
        )
        for refs, frozen in mismatches:
            with self.assertRaises(DENIED):
                self.observe(refs=refs, frozen=frozen)
        with self.assertRaises(PermissionError):
            self.observe(provider=files.BrainFileFixtures())

    def test_observation_and_capture_open_files_read_only(self):
        real_open = files.os.open
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

        def read_only_open(path, flags, *args, **kwargs):
            self.assertEqual(flags & write_flags, 0)
            return real_open(path, flags, *args, **kwargs)

        content_before = self.path.read_bytes()
        with patch.object(files.os, 'open', side_effect=read_only_open):
            entry = self.observe()[0]
            self.provider.capture(self.owner, self.ref, expected_entry=entry)
        self.assertEqual(self.path.read_bytes(), content_before)

    # Who may ask, and with what metadata --------------------------------------

    def test_owner_principal_and_absolute_canonical_brain_root_are_required(self):
        refused_principals = (
            Principal('agent', 'solver', str(self.root)),
            Principal('owner', '', str(self.root)),
            Principal('owner', 'owner', 'relative/brain'),
            Principal('owner', 'owner', str(self.path)),
            Principal('owner', 'owner', str(self.root / 'missing')),
            SimpleNamespace(kind='owner', id='owner', brain_id=str(self.root), by='owner:owner'),
        )
        for principal in refused_principals:
            with self.subTest(principal=principal), self.assertRaises(DENIED):
                self.observe(owner=principal)

    def test_foreign_brain_and_different_owner_cannot_reuse_a_frozen_grant(self):
        inventory = self.observe()
        other_brain = self.root.with_name('other-brain')
        (other_brain / 'reports').mkdir(parents=True)
        (other_brain / 'reports' / 'input.txt').write_bytes(self.raw)
        for stranger in (
            Principal('owner', 'other-owner', str(self.root)),
            Principal('owner', 'owner', str(other_brain)),
        ):
            with self.assertRaises(IM.ConflictError):
                self.observe(owner=stranger, frozen=inventory)

    def test_no_root_hash_identity_or_permission_can_be_supplied_as_initial_metadata(self):
        for field in PROVIDER_ONLY_FIELDS:
            with self.assertRaises(ValueError):
                files.BrainFileFixtures({self.ref: {**self.metadata, field: 'client-assertion'}})

    def test_snapshot_version_is_explicitly_unsupported_and_metadata_must_be_aware(self):
        invalid_metadata = (
            ('freshness_policy', 'snapshot_version'),
            ('timezone', 'invalid/timezone'),
            ('cutoff', '2026-09-30'),
            ('schema', ''),
        )
        for field, value in invalid_metadata:
            with self.assertRaises(ValueError):
                files.BrainFileFixtures({self.ref: {**self.metadata, field: value}})

    def test_unsafe_hidden_and_secret_paths_are_denied_before_file_read(self):
        for relative in REFUSED_PATHS:
            ref = 'brain-file:' + relative
            with self.subTest(path=relative), self.assertRaises(DENIED):
                provider = files.BrainFileFixtures({ref: self.metadata})
                provider(self.owner, [ref])
        for ref in ('file:reports/input.txt', self.ref + '?token=synthetic', 'brain-file:'):
            with self.assertRaises(DENIED):
                files.BrainFileFixtures({ref: self.metadata})(self.owner, [ref])

    def test_credentials_binary_invalid_utf8_and_oversized_input_are_rejected_without_echo(self):
        credential = 'api_key=sk-' + 'x' * 40
        unusable_contents = (
            credential.encode(),
            b'\xff\xfe',
            b'NUL\x00binary',
            b'x' * (files.MAX_ASSET_BYTES + 1),
        )
        for content in unusable_contents:
            self.path.write_bytes(content)
            with self.assertRaises(DENIED) as caught:
                self.observe()
            self.assertNotIn(credential, str(caught.exception))

    # The file system changing under a frozen inventory ------------------------

    def test_same_content_file_replacement_and_root_replacement_invalidate_identity(self):
        inventory = self.observe()
        replacement = self.path.with_name('replacement.txt')
        replacement.write_bytes(self.raw)
        os.replace(replacement, self.path)
        with self.assertRaises(IM.ConflictError):
            self.observe(frozen=inventory)
        inventory = self.observe()
        self.root.rename(self.root.with_name('old-brain'))
        self.root.mkdir()
        (self.root / 'reports').mkdir()
        self.path.write_bytes(self.raw)
        with self.assertRaises(IM.ConflictError):
            self.observe(frozen=inventory)

    def test_missing_tombstoned_parent_and_unreadable_file_invalidate_frozen_inventory(self):
        inventory = self.observe()
        reports = self.path.parent
        tombstone = reports.with_name('tombstone')
        reports.rename(tombstone)
        with self.assertRaises(DENIED):
            self.observe(frozen=inventory)
        tombstone.rename(reports)
        with patch.object(files, '_read_stable', side_effect=PermissionError('synthetic denial')):
            with self.assertRaises(PermissionError):
                self.observe(frozen=inventory)

    def test_mode_change_and_acl_projection_change_revoke_the_frozen_permission(self):
        inventory = self.observe()
        mode = self.path.stat().st_mode
        try:
            self.path.chmod(mode & ~0o222)
            with self.assertRaises(IM.ConflictError):
                self.observe(frozen=inventory)
        finally:
            self.path.chmod(mode)
        inventory = self.observe()
        real_acl_hash = files._acl_hash

        def acl_changed_for_input(path):
            return 'e' * 64 if path == self.path else real_acl_hash(path)

        with patch.object(files, '_acl_hash', side_effect=acl_changed_for_input):
            with self.assertRaises(IM.ConflictError):
                self.observe(frozen=inventory)
        with patch.object(files, '_acl_hash', side_effect=OSError('synthetic ACL read failure')):
            with self.assertRaises(PermissionError):
                self.observe(frozen=inventory)

    def test_link_or_junction_on_root_parent_or_file_is_rejected(self):
        real_lstat = files.Path.lstat
        for target in (self.root, self.path.parent, self.path):

            def lstat_marking_target(path, *args, **kwargs):
                result = real_lstat(path, *args, **kwargs)
                return ReparseStat(result) if path == target else result

            with patch.object(files.Path, 'lstat', lstat_marking_target):
                with self.assertRaises(DENIED):
                    self.observe()

    def test_hard_linked_input_is_denied_even_with_a_safe_relative_name(self):
        link = self.path.with_name('linked.txt')
        try:
            os.link(self.path, link)
        except OSError as error:
            self.skipTest('Scratch filesystem cannot create a hard link: ' + type(error).__name__)
        with self.assertRaises(PermissionError):
            self.observe()

    def test_edit_after_bounded_read_cannot_return_stale_inventory_or_capture(self):
        inventory = self.observe()
        real_read = files._read_stable

        def read_then_edit(path, *args, **kwargs):
            result = real_read(path, *args, **kwargs)
            self.path.write_bytes(b'changed after read completed')
            return result

        with patch.object(files, '_read_stable', side_effect=read_then_edit):
            with self.assertRaises(IM.ConflictError):
                self.observe(frozen=inventory)
        self.path.write_bytes(self.raw)
        inventory = self.observe()
        with patch.object(files, '_read_stable', side_effect=read_then_edit):
            with self.assertRaises(IM.ConflictError):
                self.provider.capture(self.owner, self.ref, expected_entry=inventory[0])

    def test_later_capture_cannot_hide_an_earlier_members_current_content_or_acl_drift(self):
        provider, refs, inventory = self.two_file_provider()
        real_capture, real_acl_hash = provider._capture, files._acl_hash
        acl_revoked = False

        def acl_hash(path):
            return 'e' * 64 if acl_revoked and path == self.path else real_acl_hash(path)

        for drift in ('current_content', 'acl'):
            self.path.write_bytes(self.raw)
            acl_revoked = False
            inventory = provider(self.owner, refs)

            def capture_then_drift_first_file(principal, ref, metadata):
                nonlocal acl_revoked
                result = real_capture(principal, ref, metadata)
                if ref == SECOND_REF:
                    if drift == 'current_content':
                        self.path.write_bytes(b'earlier member changed during later capture')
                    else:
                        acl_revoked = True
                return result

            with (
                self.subTest(drift=drift),
                patch.object(provider, '_capture', side_effect=capture_then_drift_first_file),
                patch.object(files, '_acl_hash', side_effect=acl_hash),
            ):
                with self.assertRaises(IM.ConflictError):
                    provider(self.owner, refs, frozen_inventory=inventory)

    def test_root_replacement_after_later_capture_cannot_return_a_frozen_inventory(self):
        provider, refs, inventory = self.two_file_provider()
        real_capture = provider._capture
        root_replaced = False

        def capture_then_replace_root(principal, ref, metadata):
            nonlocal root_replaced
            result = real_capture(principal, ref, metadata)
            if ref == SECOND_REF and not root_replaced:
                root_replaced = True
                self.root.rename(self.root.with_name('replaced-brain'))
                (self.root / 'reports').mkdir(parents=True)
                self.path.write_bytes(self.raw)
                self.path.with_name('second.txt').write_bytes(SECOND_BYTES)
            return result

        with patch.object(provider, '_capture', side_effect=capture_then_replace_root):
            with self.assertRaises(IM.ConflictError):
                provider(self.owner, refs, frozen_inventory=inventory)
        self.assertTrue(root_replaced)


if __name__ == '__main__':
    unittest.main()
