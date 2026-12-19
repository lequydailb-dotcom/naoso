"""Capturing the host context for a trial copies protected files byte for byte and
never repairs, creates or rewrites any of them."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import os
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

TEST_ROOT = Path(tempfile.mkdtemp(prefix='improvement-trial-context-'))

# The server reads these locations at import time, so set them first.
ISOLATED_DIRS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
)
for env_name, folder in ISOLATED_DIRS:
    os.environ[env_name] = str(TEST_ROOT / folder)

from improvement_store import _hash  # noqa: E402, F401

if importlib.util.find_spec('improvement_trial_context'):
    import improvement_trial_context as IC
else:
    IC = None

ONE_MEBIBYTE = 1024 * 1024
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
OWNER_TEXT_BYTES = "Keep the owner's rule exactly.\r\nKhông sửa luật chủ.\r\n".encode('utf-8')


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def make_directory_link(link, target):
    """Junction on Windows, symlink elsewhere. Returns the mklink exit code or 0."""
    if os.name != 'nt':
        link.symlink_to(target, target_is_directory=True)
        return 0
    command = ['cmd', '/c', 'mklink', '/J', str(link), str(target)]
    return subprocess.run(command, capture_output=True).returncode


class TrialContextTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IC, 'Read-only host context capture is not implemented')
        self.root = Path(tempfile.mkdtemp(prefix='brain-', dir=TEST_ROOT))
        self.surface = dict(kind='agent_dm', agent_key='agent-1', channel='web', language='vi')
        self.owner_raw = OWNER_TEXT_BYTES
        self.owner = self.root / 'CLAUDE.md'
        self.owner.write_bytes(self.owner_raw)
        self.memory = self.root / 'memory' / 'MEMORY.md'
        self.memory.parent.mkdir()
        self.memory.write_bytes(b'Frozen shared memory.\n')

    def source(self, ref='owner-rules', relative='CLAUDE.md', **fields):
        root = fields.pop('root', self.root)
        return IC.ContextSource(ref, root, relative, **fields)

    def both_sources(self):
        return [self.source(), self.source('shared-memory', 'memory/MEMORY.md')]

    def capture(self, sources=None, **options):
        surface = options.pop('surface', self.surface)
        complete_plan = options.pop('complete_plan', True)
        return IC.capture_context(
            sources or [self.source()], surface=surface, complete_plan=complete_plan, **options
        )

    def owner_edit_keeping_size(self):
        return self.owner_raw.replace(b'Keep', b'KEEP')

    def test_full_text_is_kept_and_only_closed_metadata_is_returned(self):
        snapshot = self.capture(self.both_sources())
        self.assertEqual(
            set(snapshot), {'version', 'surface', 'plan_hash', 'sources', 'baseline_context'}
        )
        self.assertEqual(snapshot['version'], 1)
        self.assertEqual(snapshot['surface'], self.surface)
        baseline = snapshot['baseline_context']
        rendered = baseline['content']
        self.assertEqual(baseline['coverage'], 'complete')
        self.assertEqual(baseline['hash'], sha256_hex(rendered.encode('utf-8')))
        self.assertIn(self.owner_raw, rendered.encode('utf-8'))
        self.assertLess(rendered.index('owner-rules'), rendered.index('shared-memory'))
        owner_pin = snapshot['sources'][0]
        self.assertEqual(
            set(owner_pin), {'ref', 'root', 'relative', 'required', 'present', 'identity', 'hash'}
        )
        self.assertEqual(owner_pin['hash'], sha256_hex(self.owner_raw))
        self.assertEqual(owner_pin['root'], str(self.root.resolve()))
        self.assertTrue(owner_pin['required'])
        self.assertTrue(owner_pin['present'])
        self.assertIsNotNone(owner_pin['identity'])
        self.assertNotIn("Keep the owner's rule", str(snapshot['sources']))
        # Nothing on disk moved.
        self.assertEqual(self.owner.read_bytes(), self.owner_raw)
        self.assertFalse((self.root / '.naota').exists())

    def test_replaying_the_same_plan_gives_the_same_result_and_leaves_inputs_alone(self):
        sources = self.both_sources()
        surface_copy = copy.deepcopy(self.surface)
        self.assertEqual(
            self.capture(sources, surface=surface_copy),
            self.capture(sources, surface=surface_copy),
        )
        self.assertEqual(surface_copy, self.surface)
        with self.assertRaises((AttributeError, TypeError)):
            sources[0].relative = 'memory/MEMORY.md'

    def test_partial_plan_is_never_promoted_to_complete(self):
        partial = self.capture(complete_plan=False)
        self.assertEqual(partial['baseline_context']['coverage'], 'unknown')
        self.assertNotEqual(partial['plan_hash'], self.capture()['plan_hash'])

    def test_missing_optional_file_is_recorded_and_missing_required_file_fails(self):
        optional = self.source('optional-note', 'memory/OPTIONAL.md', required=False)
        snapshot = self.capture([self.source(), optional])
        self.assertEqual(snapshot['baseline_context']['coverage'], 'complete')
        optional_pin = snapshot['sources'][1]
        self.assertFalse(optional_pin['present'])
        self.assertIsNone(optional_pin['identity'])
        self.assertIsNone(optional_pin['hash'])
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture([self.source('missing-rule', 'MISSING.md')])

    def test_order_surface_and_required_flag_all_feed_the_plan_hash(self):
        sources = self.both_sources()
        baseline = self.capture(sources)
        variants = (
            self.capture(sources[::-1]),
            self.capture(sources, surface={**self.surface, 'language': 'en'}),
            self.capture([self.source(required=False), sources[1]]),
        )
        for variant in variants:
            self.assertNotEqual(variant['plan_hash'], baseline['plan_hash'])
        reversed_context = self.capture(sources[::-1])['baseline_context']
        self.assertNotEqual(reversed_context['hash'], baseline['baseline_context']['hash'])

    def test_excluded_target_refs_never_enter_the_context(self):
        with self.assertRaises(ValueError):
            self.capture(excluded_refs=['owner-rules'])
        excluding_other = self.capture(excluded_refs=['mutable-skill'])
        plain = self.capture()
        self.assertNotEqual(excluding_other['plan_hash'], plain['plan_hash'])

    def test_an_excluded_path_cannot_slip_in_under_another_ref(self):
        for excluded in ('CLAUDE.md', 'claude.MD'):
            with (
                self.subTest(excluded=excluded),
                self.assertRaisesRegex(ValueError, 'excluded_context_source'),
            ):
                self.capture([self.source('innocent-alias')], excluded_refs=[excluded])

    def test_repeated_refs_or_the_same_file_under_two_names_fail(self):
        clashing_lists = (
            [self.source(), self.source('owner-rules', 'memory/MEMORY.md')],
            [self.source(), self.source('other-ref', 'CLAUDE.md')],
            [self.source(), self.source('other-ref', 'claude.md')],
        )
        for clashing in clashing_lists:
            with self.subTest(sources=clashing), self.assertRaises(ValueError):
                self.capture(clashing)

    def test_an_edit_that_keeps_size_and_mtime_still_changes_the_hash(self):
        before = self.capture()
        old_stat = self.owner.stat()
        self.owner.write_bytes(self.owner_edit_keeping_size())
        os.utime(self.owner, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        after = self.capture()
        self.assertEqual(before['plan_hash'], after['plan_hash'])
        self.assertNotEqual(before['sources'][0]['hash'], after['sources'][0]['hash'])
        self.assertNotEqual(before['baseline_context']['hash'], after['baseline_context']['hash'])

    def test_swapping_in_a_copy_with_equal_bytes_changes_identity(self):
        before = self.capture()
        copy_file = self.root / 'replacement.md'
        copy_file.write_bytes(self.owner_raw)
        copy_file.replace(self.owner)
        after = self.capture()
        self.assertEqual(before['sources'][0]['hash'], after['sources'][0]['hash'])
        self.assertNotEqual(before['sources'][0]['identity'], after['sources'][0]['identity'])

    def test_non_portable_relative_paths_are_refused(self):
        bad_paths = (
            '../CLAUDE.md',
            '/CLAUDE.md',
            'C:CLAUDE.md',
            'C:/CLAUDE.md',
            '//host/share',
            'memory\\MEMORY.md',
            'memory/./MEMORY.md',
            'memory//MEMORY.md',
            'memory/CON.txt',
            'memory/trailing. ',
        )
        for bad_path in bad_paths:
            with self.subTest(relative=bad_path), self.assertRaises(ValueError):
                self.capture([self.source(relative=bad_path)])

    def test_root_has_to_be_an_existing_absolute_folder(self):
        for bad_root in (Path('relative-brain'), self.root / 'missing', self.owner):
            with self.subTest(root=bad_root), self.assertRaises(ValueError):
                self.capture([self.source(root=bad_root, required=False)])

    def test_linked_root_or_linked_parent_folder_is_refused(self):
        outside = Path(tempfile.mkdtemp(prefix='outside-', dir=TEST_ROOT))
        (outside / 'CLAUDE.md').write_bytes(self.owner_raw)
        linked = self.root / 'linked'
        exit_code = make_directory_link(linked, outside)
        if os.name == 'nt':
            self.assertEqual(exit_code, 0, 'Windows junction test must execute')
        through_link = (self.source(root=linked), self.source(relative='linked/CLAUDE.md'))
        for linked_source in through_link:
            with self.subTest(source=linked_source), self.assertRaises(ValueError):
                self.capture([linked_source])

    def test_bad_utf8_huge_files_and_credentials_fail_instead_of_being_cut(self):
        unusable = (
            b'\xff',
            b'x' * (ONE_MEBIBYTE + 1),
            b'Authorization: Bearer syntheticcredential123456789',
        )
        for bad_bytes in unusable:
            self.owner.write_bytes(bad_bytes)
            with (
                self.subTest(size=len(bad_bytes)),
                self.assertRaisesRegex(ValueError, 'insufficient_source'),
            ):
                self.capture()

    def test_size_limit_counts_every_source_plus_headers(self):
        half_and_a_bit = 600 * 1024
        self.owner.write_bytes(b'a' * half_and_a_bit)
        self.memory.write_bytes(b'b' * half_and_a_bit)
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture(self.both_sources())
        self.owner.write_bytes(b'a' * ONE_MEBIBYTE)
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture()

    def test_malformed_plans_flags_and_surfaces_are_refused(self):
        plain_dict_claiming_coverage = dict(
            ref='owner-rules',
            root=str(self.root),
            relative='CLAUDE.md',
            required=True,
            coverage='complete',
        )
        bad_source_lists = (
            [],
            {},
            [plain_dict_claiming_coverage],
            [self.source(required='true')],
            [self.source(ref='owner\nforged-header')],
        )
        for bad_list in bad_source_lists:
            with self.subTest(sources=bad_list), self.assertRaises(ValueError):
                IC.capture_context(bad_list, surface=self.surface, complete_plan=True)
        for bad_flag in (None, 1, 'true'):
            with self.subTest(flag=bad_flag), self.assertRaises(ValueError):
                self.capture(complete_plan=bad_flag)
        for bad_surface in ({}, [], {'key': float('nan')}, {'api_key': 'credential'}):
            with self.subTest(surface=bad_surface), self.assertRaises(ValueError):
                self.capture(surface=bad_surface)

    def test_capture_only_opens_files_for_reading(self):
        original_open = IC.os.open

        def open_read_only(path, flags, *args, **kwargs):
            self.assertFalse(flags & WRITE_FLAGS)
            return original_open(path, flags, *args, **kwargs)

        with patch.object(IC.os, 'open', side_effect=open_read_only):
            snapshot = self.capture()
        self.assertEqual(snapshot['baseline_context']['coverage'], 'complete')
        self.assertEqual(self.owner.read_bytes(), self.owner_raw)

    def test_subclass_with_extra_fields_is_refused(self):
        @dataclass(frozen=True)
        class SourceClaimingCoverage(IC.ContextSource):
            coverage: str = 'complete'

        with self.assertRaises(ValueError):
            self.capture([SourceClaimingCoverage('owner-rules', self.root, 'CLAUDE.md')])

    def test_dangling_link_does_not_count_as_a_missing_optional_file(self):
        dangling = self.root / 'broken'
        exit_code = make_directory_link(dangling, TEST_ROOT / 'missing-junction-target')
        if os.name == 'nt':
            self.assertEqual(exit_code, 0, 'Broken junction protection must be exercised')
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture([self.source('optional', 'broken/CLAUDE.md', required=False)])

    def test_owner_file_edited_while_memory_is_read_spoils_the_capture(self):
        original_open = IC.os.open
        edits_done = []

        def edit_owner_when_memory_opens(path, *args, **kwargs):
            if Path(path) == self.memory and not edits_done:
                self.owner.write_bytes(self.owner_edit_keeping_size())
                edits_done.append(path)
            return original_open(path, *args, **kwargs)

        with (
            patch.object(IC.os, 'open', side_effect=edit_owner_when_memory_opens),
            self.assertRaisesRegex(ValueError, 'insufficient_source'),
        ):
            self.capture(self.both_sources())

    def test_optional_file_removed_between_stat_and_open_is_an_unstable_read(self):
        original_open = IC.os.open

        def delete_owner_then_open(path, *args, **kwargs):
            if Path(path) == self.owner:
                self.owner.unlink()  # stat already ran, the read now finds nothing
            return original_open(path, *args, **kwargs)

        with (
            patch.object(IC.os, 'open', side_effect=delete_owner_then_open),
            self.assertRaisesRegex(ValueError, 'insufficient_source'),
        ):
            self.capture([self.source(required=False)])

    def test_a_hard_link_cannot_bring_the_owner_rules_in_twice(self):
        os.link(self.owner, self.root / 'alias.md')
        with self.assertRaises(ValueError):
            self.capture([self.source(), self.source('alias-ref', 'alias.md')])


if __name__ == '__main__':
    unittest.main()
