"""Owner brain files used as trial sources, read from a throwaway brain folder.

Only real files in a temporary directory are touched: no connector, no model, no shell
and no production credential.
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

INPUT_TEXT = 'Owner selected UTF-8 input\r\nDữ liệu nguyên vẹn.\r\n'
SECOND_REF = 'brain-file:reports/second.txt'
SECOND_BYTES = b'second authorized source'
ACCESS_ERRORS = (PermissionError, ValueError)

# Fields a caller must never be able to inject into the starting metadata.
SERVER_OWNED_FIELDS = (
    'root',
    'source_hash',
    'identity',
    'permission_id',
    'permission_version',
    'grant_hash',
)
INVALID_METADATA = (
    ('freshness_policy', 'snapshot_version'),
    ('timezone', 'invalid/timezone'),
    ('cutoff', '2026-09-30'),
    ('schema', ''),
)
# Relative names that must be refused before any byte of the file is read.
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


class _ReparsePointStat:
    """Wraps an lstat result so it looks like a Windows symlink or junction."""

    st_file_attributes = 0x400

    def __init__(self, real_stat):
        self.real_stat = real_stat

    def __getattr__(self, name):
        return getattr(self.real_stat, name)


class BrainFileFixtureTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(files, 'Concrete owner brain file source provider is not implemented')
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / 'brain'
        self.input_bytes = INPUT_TEXT.encode()
        self.input_path = self.root / 'reports' / 'input.txt'
        self._lay_out_brain(self.root)
        self.ref = 'brain-file:reports/input.txt'
        self.owner = Principal('owner', 'owner', str(self.root))
        self.metadata = {
            'timezone': 'Asia/Ho_Chi_Minh',
            'data_period': '2026-09',
            'cutoff': '2026-09-30T23:59:59+07:00',
            'schema': 'text/plain',
            'freshness_policy': 'require_current_version',
        }
        self.provider = files.BrainFileFixtures({self.ref: self.metadata})

    def _lay_out_brain(self, root):
        (root / 'reports').mkdir(parents=True)
        (root / 'reports' / 'input.txt').write_bytes(self.input_bytes)

    def _inventory(self, *, provider=None, owner=None, refs=None, frozen=None):
        source = provider or self.provider
        principal = owner or self.owner
        wanted = [self.ref] if refs is None else refs
        return source(principal, wanted, frozen_inventory=frozen)

    def _capture(self, entry, provider=None):
        source = provider or self.provider
        return source.capture(self.owner, self.ref, expected_entry=entry)

    def _two_file_provider(self):
        second_path = self.input_path.with_name('second.txt')
        second_path.write_bytes(SECOND_BYTES)
        provider = files.BrainFileFixtures({self.ref: self.metadata, SECOND_REF: self.metadata})
        return provider, [self.ref, SECOND_REF], second_path

    def test_inventory_carries_metadata_only_and_capture_returns_exact_bytes(self):
        inventory = self._inventory()
        self.assertEqual(len(inventory), 1)
        entry = inventory[0]
        content_hash = hashlib.sha256(self.input_bytes).hexdigest()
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
        self.assertNotIn(self.input_bytes.decode(), str(inventory))
        captured = self._capture(entry)
        manifest = captured['manifest']
        self.assertEqual(set(captured), {'raw', 'fixture', 'manifest'})
        self.assertEqual(captured['raw'], self.input_bytes)
        self.assertEqual(captured['fixture'], self.input_bytes)
        self.assertNotIn('grant_hash', manifest)
        self.assertNotIn('captured_at', manifest)
        self.assertEqual(manifest['freshness'], 'current')
        self.assertEqual(manifest['source_version'], content_hash)

    def test_frozen_inventory_rechecks_without_metadata_and_refuses_an_edited_file(self):
        inventory = self._inventory()
        bare_provider = files.BrainFileFixtures()
        self.assertEqual(self._inventory(provider=bare_provider, frozen=inventory), inventory)
        self.assertEqual(self._capture(inventory[0], bare_provider)['raw'], self.input_bytes)
        self.input_path.write_bytes(b'owner edited current input')
        with self.assertRaises(IM.ConflictError):
            self._inventory(provider=bare_provider, frozen=inventory)
        with self.assertRaises(IM.ConflictError):
            self._capture(inventory[0], bare_provider)

    def test_swapping_in_an_identical_file_or_a_rebuilt_brain_breaks_identity(self):
        frozen = self._inventory()
        twin = self.input_path.with_name('replacement.txt')
        twin.write_bytes(self.input_bytes)
        os.replace(twin, self.input_path)
        with self.assertRaises(IM.ConflictError):
            self._inventory(frozen=frozen)
        frozen = self._inventory()
        self.root.rename(self.root.with_name('old-brain'))
        self._lay_out_brain(self.root)
        with self.assertRaises(IM.ConflictError):
            self._inventory(frozen=frozen)

    def test_only_an_owner_with_an_absolute_existing_brain_folder_may_read(self):
        brain = str(self.root)
        rejected = (
            Principal('agent', 'solver', brain),
            Principal('owner', '', brain),
            Principal('owner', 'owner', 'relative/brain'),
            Principal('owner', 'owner', str(self.input_path)),
            Principal('owner', 'owner', str(self.root / 'missing')),
            SimpleNamespace(kind='owner', id='owner', brain_id=brain, by='owner:owner'),
        )
        for principal in rejected:
            with self.subTest(principal=principal), self.assertRaises(ACCESS_ERRORS):
                self._inventory(owner=principal)

    def test_frozen_inventory_is_bound_to_its_owner_and_its_brain(self):
        frozen = self._inventory()
        copy_of_brain = self.root.with_name('other-brain')
        (copy_of_brain / 'reports').mkdir(parents=True)
        (copy_of_brain / 'reports' / 'input.txt').write_bytes(self.input_bytes)
        strangers = (
            Principal('owner', 'other-owner', str(self.root)),
            Principal('owner', 'owner', str(copy_of_brain)),
        )
        for stranger in strangers:
            with self.assertRaises(IM.ConflictError):
                self._inventory(owner=stranger, frozen=frozen)

    def test_starting_metadata_cannot_carry_server_owned_fields(self):
        for field in SERVER_OWNED_FIELDS:
            forged = {**self.metadata, field: 'client-assertion'}
            with self.assertRaises(ValueError):
                files.BrainFileFixtures({self.ref: forged})

    def test_snapshot_freshness_and_naive_or_empty_metadata_are_refused(self):
        for field, bad_value in INVALID_METADATA:
            with self.assertRaises(ValueError):
                files.BrainFileFixtures({self.ref: {**self.metadata, field: bad_value}})

    def test_unsafe_hidden_or_secret_names_and_foreign_ref_shapes_are_refused(self):
        for relative in REFUSED_PATHS:
            ref = 'brain-file:' + relative
            with self.subTest(path=relative), self.assertRaises(ACCESS_ERRORS):
                provider = files.BrainFileFixtures({ref: self.metadata})
                provider(self.owner, [ref])
        for ref in ('file:reports/input.txt', self.ref + '?token=synthetic', 'brain-file:'):
            with self.assertRaises(ACCESS_ERRORS):
                files.BrainFileFixtures({ref: self.metadata})(self.owner, [ref])

    def test_missing_folder_or_unreadable_file_fails_revalidation(self):
        frozen = self._inventory()
        reports = self.input_path.parent
        moved_away = reports.with_name('tombstone')
        reports.rename(moved_away)
        with self.assertRaises(ACCESS_ERRORS):
            self._inventory(frozen=frozen)
        moved_away.rename(reports)
        denied = PermissionError('synthetic denial')
        with patch.object(files, '_read_stable', side_effect=denied):
            with self.assertRaises(PermissionError):
                self._inventory(frozen=frozen)

    def test_read_only_mode_or_changed_acl_revokes_the_frozen_permission(self):
        frozen = self._inventory()
        saved_mode = self.input_path.stat().st_mode
        try:
            self.input_path.chmod(saved_mode & ~0o222)
            with self.assertRaises(IM.ConflictError):
                self._inventory(frozen=frozen)
        finally:
            self.input_path.chmod(saved_mode)
        frozen = self._inventory()
        real_acl_hash = files._acl_hash

        def acl_changed_for_input(path):
            if path == self.input_path:
                return 'e' * 64
            return real_acl_hash(path)

        with patch.object(files, '_acl_hash', side_effect=acl_changed_for_input):
            with self.assertRaises(IM.ConflictError):
                self._inventory(frozen=frozen)
        acl_unreadable = OSError('synthetic ACL read failure')
        with patch.object(files, '_acl_hash', side_effect=acl_unreadable):
            with self.assertRaises(PermissionError):
                self._inventory(frozen=frozen)

    def test_reparse_point_anywhere_on_the_path_is_refused(self):
        real_lstat = files.Path.lstat
        for linked in (self.root, self.input_path.parent, self.input_path):

            def fake_lstat(path, *args, **kwargs):
                info = real_lstat(path, *args, **kwargs)
                if path == linked:
                    return _ReparsePointStat(info)
                return info

            with patch.object(files.Path, 'lstat', fake_lstat):
                with self.assertRaises(ACCESS_ERRORS):
                    self._inventory()

    def test_file_with_a_second_hard_link_is_refused(self):
        alias = self.input_path.with_name('linked.txt')
        try:
            os.link(self.input_path, alias)
        except OSError as error:
            self.skipTest('Scratch filesystem cannot create a hard link: ' + type(error).__name__)
        with self.assertRaises(PermissionError):
            self._inventory()

    def test_edit_right_after_a_read_is_caught_for_inventory_and_capture(self):
        frozen = self._inventory()
        real_read = files._read_stable

        def read_then_edit(path, *args, **kwargs):
            content = real_read(path, *args, **kwargs)
            self.input_path.write_bytes(b'changed after read completed')
            return content

        with patch.object(files, '_read_stable', side_effect=read_then_edit):
            with self.assertRaises(IM.ConflictError):
                self._inventory(frozen=frozen)
        self.input_path.write_bytes(self.input_bytes)
        frozen = self._inventory()
        with patch.object(files, '_read_stable', side_effect=read_then_edit):
            with self.assertRaises(IM.ConflictError):
                self._capture(frozen[0])

    def test_drift_on_an_earlier_file_during_a_later_capture_is_still_caught(self):
        provider, refs, _ = self._two_file_provider()
        frozen = provider(self.owner, refs)
        real_capture = provider._capture
        real_acl_hash = files._acl_hash
        acl_revoked = False

        def acl_for(path):
            if acl_revoked and path == self.input_path:
                return 'e' * 64
            return real_acl_hash(path)

        for drift in ('current_content', 'acl'):
            self.input_path.write_bytes(self.input_bytes)
            acl_revoked = False
            frozen = provider(self.owner, refs)

            def capture_then_drift(principal, ref, metadata):
                nonlocal acl_revoked
                captured = real_capture(principal, ref, metadata)
                if ref == SECOND_REF:
                    if drift == 'current_content':
                        self.input_path.write_bytes(b'earlier member changed during later capture')
                    else:
                        acl_revoked = True
                return captured

            with (
                self.subTest(drift=drift),
                patch.object(provider, '_capture', side_effect=capture_then_drift),
                patch.object(files, '_acl_hash', side_effect=acl_for),
            ):
                with self.assertRaises(IM.ConflictError):
                    provider(self.owner, refs, frozen_inventory=frozen)

    def test_brain_rebuilt_during_a_later_capture_fails_revalidation(self):
        provider, refs, second_path = self._two_file_provider()
        frozen = provider(self.owner, refs)
        real_capture = provider._capture
        rebuilt = False

        def capture_then_rebuild(principal, ref, metadata):
            nonlocal rebuilt
            captured = real_capture(principal, ref, metadata)
            if ref == SECOND_REF and not rebuilt:
                rebuilt = True
                self.root.rename(self.root.with_name('replaced-brain'))
                self._lay_out_brain(self.root)
                second_path.write_bytes(SECOND_BYTES)
            return captured

        with patch.object(provider, '_capture', side_effect=capture_then_rebuild):
            with self.assertRaises(IM.ConflictError):
                provider(self.owner, refs, frozen_inventory=frozen)
        self.assertTrue(rebuilt)

    def test_secret_binary_bad_utf8_or_huge_input_is_refused_without_echoing_it(self):
        secret = 'api_key=sk-' + 'x' * 40
        bad_contents = (
            secret.encode(),
            b'\xff\xfe',
            b'NUL\x00binary',
            b'x' * (files.MAX_ASSET_BYTES + 1),
        )
        for content in bad_contents:
            self.input_path.write_bytes(content)
            with self.assertRaises(ACCESS_ERRORS) as caught:
                self._inventory()
            self.assertNotIn(secret, str(caught.exception))

    def test_capture_refuses_an_expected_entry_with_any_field_changed(self):
        entry = self._inventory()[0]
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
            tampered = {**entry, field: value}
            with (
                self.subTest(field=field),
                self.assertRaises((IM.ConflictError, ValueError, PermissionError)),
            ):
                self._capture(tampered)

    def test_metadata_is_copied_at_start_and_frozen_refs_must_match_exactly(self):
        self.metadata['schema'] = 'caller-mutated'
        self.assertEqual(self._inventory()[0]['schema'], 'text/plain')
        frozen = self._inventory()
        mismatches = (
            ([], frozen),
            ([self.ref, self.ref], frozen),
            ([self.ref], []),
            (['brain-file:other.txt'], frozen),
            ([self.ref], [*frozen, {**frozen[0], 'identity': 'f' * 64}]),
        )
        for refs, inventory in mismatches:
            with self.assertRaises(ACCESS_ERRORS):
                self._inventory(refs=refs, frozen=inventory)
        with self.assertRaises(PermissionError):
            self._inventory(provider=files.BrainFileFixtures())

    def test_reads_never_open_the_file_for_writing(self):
        real_open = files.os.open
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

        def read_only_open(path, flags, *args, **kwargs):
            self.assertEqual(flags & write_flags, 0)
            return real_open(path, flags, *args, **kwargs)

        untouched = self.input_path.read_bytes()
        with patch.object(files.os, 'open', side_effect=read_only_open):
            entry = self._inventory()[0]
            self._capture(entry)
        self.assertEqual(self.input_path.read_bytes(), untouched)


if __name__ == '__main__':
    unittest.main()
