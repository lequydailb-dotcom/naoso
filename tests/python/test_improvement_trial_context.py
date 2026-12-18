"""Host context capture for trials: exact protected bytes, no repairs, no writes.

The capture follows a host plan (ordered sources plus surface) and records each
source's hash and identity. It must keep the owner's bytes as they are, refuse
anything ambiguous instead of guessing, and never touch the files it reads.
"""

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
# Point state into scratch before any NAOTA module reads the environment.
SCRATCH_ENV_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}
for variable, folder in SCRATCH_ENV_FOLDERS.items():
    os.environ[variable] = str(TEST_ROOT / folder)

from improvement_store import _hash  # noqa: E402

if importlib.util.find_spec('improvement_trial_context'):
    import improvement_trial_context as IC
else:
    IC = None

OWNER_RULES = "Keep the owner's rule exactly.\r\nKhông sửa luật chủ.\r\n".encode('utf-8')
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
ONE_MEBIBYTE = 1024 * 1024

UNPORTABLE_PATHS = (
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


def sha(content):
    return hashlib.sha256(content).hexdigest()


def link_directory(link, target):
    """A junction on Windows, a directory symlink elsewhere; return mklink's exit code."""
    if os.name == 'nt':
        result = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True
        )
        return result.returncode
    link.symlink_to(target, target_is_directory=True)
    return 0


class TrialContextTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IC, 'Read-only host context capture is not implemented')
        self.root = Path(tempfile.mkdtemp(prefix='brain-', dir=TEST_ROOT))
        self.owner = self.root / 'CLAUDE.md'
        self.owner_plain = OWNER_RULES
        self.owner.write_bytes(self.owner_plain)
        self.memory = self.root / 'memory' / 'MEMORY.md'
        self.memory.parent.mkdir()
        self.memory.write_bytes(b'Frozen shared memory.\n')
        self.surface = {
            'kind': 'agent_dm',
            'agent_key': 'agent-1',
            'channel': 'web',
            'language': 'vi',
        }

    def source(self, ref='owner-rules', relative='CLAUDE.md', **changes):
        return IC.ContextSource(ref, changes.pop('root', self.root), relative, **changes)

    def memory_source(self):
        return self.source('shared-memory', 'memory/MEMORY.md')

    def capture(self, sources=None, **changes):
        return IC.capture_context(
            sources or [self.source()],
            surface=changes.pop('surface', self.surface),
            complete_plan=changes.pop('complete_plan', True),
            **changes,
        )

    def edit_owner_keeping_stat(self):
        """Change one word of the owner file while keeping its size and timestamps."""
        stat = self.owner.stat()
        self.owner.write_bytes(self.owner_plain.replace(b'Keep', b'KEEP'))
        os.utime(self.owner, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    # A good capture ------------------------------------------------------------

    def test_capture_preserves_full_utf8_crlf_and_returns_closed_metadata(self):
        snapshot = self.capture([self.source(), self.memory_source()])
        self.assertEqual(
            set(snapshot), {'version', 'surface', 'plan_hash', 'sources', 'baseline_context'}
        )
        self.assertEqual(snapshot['version'], 1)
        self.assertEqual(snapshot['surface'], self.surface)
        context = snapshot['baseline_context']
        self.assertEqual(context['coverage'], 'complete')
        self.assertEqual(context['hash'], sha(context['content'].encode('utf-8')))
        self.assertIn(self.owner_plain, context['content'].encode('utf-8'))
        self.assertLess(
            context['content'].index('owner-rules'), context['content'].index('shared-memory')
        )
        owner_record = snapshot['sources'][0]
        self.assertEqual(
            set(owner_record),
            {'ref', 'root', 'relative', 'required', 'present', 'identity', 'hash'},
        )
        self.assertEqual(owner_record['hash'], sha(self.owner_plain))
        self.assertEqual(owner_record['root'], str(self.root.resolve()))
        self.assertTrue(owner_record['required'])
        self.assertTrue(owner_record['present'])
        self.assertIsNotNone(owner_record['identity'])
        # Source records hold hashes, never the text itself.
        self.assertNotIn("Keep the owner's rule", str(snapshot['sources']))
        self.assertEqual(self.owner.read_bytes(), self.owner_plain)
        self.assertFalse((self.root / '.naota').exists())

    def test_same_plan_and_bytes_replay_deterministically_without_mutating_plan(self):
        sources = [self.source(), self.memory_source()]
        surface = copy.deepcopy(self.surface)
        first = self.capture(sources, surface=surface)
        again = self.capture(sources, surface=surface)
        self.assertEqual(first, again)
        self.assertEqual(surface, self.surface)
        with self.assertRaises((AttributeError, TypeError)):
            sources[0].relative = 'memory/MEMORY.md'

    def test_capture_is_not_permitted_to_write_or_heal_sources(self):
        real_open = IC.os.open

        def read_only_open(path, flags, *args, **kwargs):
            self.assertFalse(flags & WRITE_FLAGS)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(IC.os, 'open', side_effect=read_only_open):
            snapshot = self.capture()
        self.assertEqual(snapshot['baseline_context']['coverage'], 'complete')
        self.assertEqual(self.owner.read_bytes(), self.owner_plain)

    # What the plan hash covers -------------------------------------------------

    def test_incomplete_host_plan_never_infers_complete_from_present_files(self):
        snapshot = self.capture(complete_plan=False)
        self.assertEqual(snapshot['baseline_context']['coverage'], 'unknown')
        self.assertNotEqual(snapshot['plan_hash'], self.capture()['plan_hash'])

    def test_absent_optional_source_is_explicit_and_required_absence_is_insufficient(self):
        optional = self.source('optional-note', 'memory/OPTIONAL.md', required=False)
        snapshot = self.capture([self.source(), optional])
        self.assertEqual(snapshot['baseline_context']['coverage'], 'complete')
        optional_record = snapshot['sources'][1]
        self.assertFalse(optional_record['present'])
        self.assertIsNone(optional_record['identity'])
        self.assertIsNone(optional_record['hash'])
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture([self.source('missing-rule', 'MISSING.md')])

    def test_order_surface_and_required_flag_are_part_of_the_host_plan_pin(self):
        sources = [self.source(), self.memory_source()]
        original = self.capture(sources)
        variations = (
            self.capture(list(reversed(sources))),
            self.capture(sources, surface={**self.surface, 'language': 'en'}),
            self.capture([self.source(required=False), sources[1]]),
        )
        for variation in variations:
            self.assertNotEqual(variation['plan_hash'], original['plan_hash'])
        self.assertNotEqual(
            self.capture(list(reversed(sources)))['baseline_context']['hash'],
            original['baseline_context']['hash'],
        )

    def test_excluded_mutable_target_refs_are_never_duplicated_into_context(self):
        with self.assertRaises(ValueError):
            self.capture(excluded_refs=['owner-rules'])
        with_exclusion = self.capture(excluded_refs=['mutable-skill'])
        without_exclusion = self.capture()
        self.assertNotEqual(with_exclusion['plan_hash'], without_exclusion['plan_hash'])

    def test_excluded_canonical_path_cannot_be_hidden_behind_a_source_ref_alias(self):
        for excluded in ('CLAUDE.md', 'claude.MD'):
            with (
                self.subTest(excluded=excluded),
                self.assertRaisesRegex(ValueError, 'excluded_context_source'),
            ):
                self.capture([self.source('innocent-alias')], excluded_refs=[excluded])

    # Content changes ----------------------------------------------------------

    def test_same_size_timestamp_preserved_edit_changes_the_source_hash(self):
        before = self.capture()
        self.edit_owner_keeping_stat()
        after = self.capture()
        self.assertEqual(before['plan_hash'], after['plan_hash'])
        self.assertNotEqual(before['sources'][0]['hash'], after['sources'][0]['hash'])
        self.assertNotEqual(before['baseline_context']['hash'], after['baseline_context']['hash'])

    def test_replacing_source_with_same_bytes_changes_identity(self):
        before = self.capture()
        replacement = self.root / 'replacement.md'
        replacement.write_bytes(self.owner_plain)
        replacement.replace(self.owner)
        after = self.capture()
        self.assertEqual(before['sources'][0]['hash'], after['sources'][0]['hash'])
        self.assertNotEqual(before['sources'][0]['identity'], after['sources'][0]['identity'])

    def test_earlier_source_changes_while_another_source_is_read_invalidate_capture(self):
        real_open, edited = IC.os.open, False

        def open_editing_owner_first(path, *args, **kwargs):
            nonlocal edited
            if Path(path) == self.memory and not edited:
                self.owner.write_bytes(self.owner_plain.replace(b'Keep', b'KEEP'))
                edited = True
            return real_open(path, *args, **kwargs)

        with (
            patch.object(IC.os, 'open', side_effect=open_editing_owner_first),
            self.assertRaisesRegex(ValueError, 'insufficient_source'),
        ):
            self.capture([self.source(), self.memory_source()])

    def test_optional_file_disappearing_after_stat_is_an_unstable_read(self):
        real_open = IC.os.open

        def delete_before_open(path, *args, **kwargs):
            if Path(path) == self.owner:
                self.owner.unlink()
            return real_open(path, *args, **kwargs)

        with (
            patch.object(IC.os, 'open', side_effect=delete_before_open),
            self.assertRaisesRegex(ValueError, 'insufficient_source'),
        ):
            self.capture([self.source(required=False)])

    # Paths, links and aliases ---------------------------------------------------

    def test_duplicate_refs_and_portable_path_aliases_are_rejected(self):
        duplicates = (
            [self.source(), self.source('owner-rules', 'memory/MEMORY.md')],
            [self.source(), self.source('other-ref', 'CLAUDE.md')],
            [self.source(), self.source('other-ref', 'claude.md')],
        )
        for sources in duplicates:
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                self.capture(sources)

    def test_portable_traversal_devices_absolute_and_ambiguous_paths_are_rejected(self):
        for relative in UNPORTABLE_PATHS:
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.capture([self.source(relative=relative)])

    def test_root_must_be_an_existing_absolute_directory(self):
        for root in (Path('relative-brain'), self.root / 'missing', self.owner):
            with self.subTest(root=root), self.assertRaises(ValueError):
                self.capture([self.source(root=root, required=False)])

    def test_linked_root_or_parent_is_rejected(self):
        outside = Path(tempfile.mkdtemp(prefix='outside-', dir=TEST_ROOT))
        (outside / 'CLAUDE.md').write_bytes(self.owner_plain)
        link = self.root / 'linked'
        exit_code = link_directory(link, outside)
        if os.name == 'nt':
            self.assertEqual(exit_code, 0, 'Windows junction test must execute')
        for linked_source in (self.source(root=link), self.source(relative='linked/CLAUDE.md')):
            with self.subTest(source=linked_source), self.assertRaises(ValueError):
                self.capture([linked_source])

    def test_broken_junction_or_symlink_is_not_an_absent_optional_source(self):
        link = self.root / 'broken'
        exit_code = link_directory(link, TEST_ROOT / 'missing-junction-target')
        if os.name == 'nt':
            self.assertEqual(exit_code, 0, 'Broken junction protection must be exercised')
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture([self.source('optional', 'broken/CLAUDE.md', required=False)])

    def test_hard_link_aliases_cannot_duplicate_the_same_owner_rules(self):
        os.link(self.owner, self.root / 'alias.md')
        with self.assertRaises(ValueError):
            self.capture([self.source(), self.source('alias-ref', 'alias.md')])

    # Content limits and malformed plans ---------------------------------------

    def test_invalid_utf8_oversize_and_credential_data_fail_without_truncation(self):
        unusable_contents = (
            b'\xff',
            b'x' * (ONE_MEBIBYTE + 1),
            b'Authorization: Bearer syntheticcredential123456789',
        )
        for content in unusable_contents:
            self.owner.write_bytes(content)
            with (
                self.subTest(size=len(content)),
                self.assertRaisesRegex(ValueError, 'insufficient_source'),
            ):
                self.capture()

    def test_total_rendered_bytes_include_headers_and_all_sources(self):
        # Two sources that fit alone but not together.
        self.owner.write_bytes(b'a' * (600 * 1024))
        self.memory.write_bytes(b'b' * (600 * 1024))
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture([self.source(), self.memory_source()])
        # Exactly the limit, which the section header then pushes over.
        self.owner.write_bytes(b'a' * ONE_MEBIBYTE)
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self.capture()

    def test_malformed_plan_flags_unknown_fields_and_empty_sources_are_rejected(self):
        plain_dict_source = dict(
            ref='owner-rules',
            root=str(self.root),
            relative='CLAUDE.md',
            required=True,
            coverage='complete',
        )
        malformed_plans = [
            [],
            {},
            [plain_dict_source],
            [self.source(required='true')],
            [self.source(ref='owner\nforged-header')],
        ]
        for sources in malformed_plans:
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                IC.capture_context(sources, surface=self.surface, complete_plan=True)
        for flag in (None, 1, 'true'):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                self.capture(complete_plan=flag)
        for surface in ({}, [], {'key': float('nan')}, {'api_key': 'credential'}):
            with self.subTest(surface=surface), self.assertRaises(ValueError):
                self.capture(surface=surface)

    def test_unknown_dataclass_fields_are_not_silently_ignored(self):
        @dataclass(frozen=True)
        class ClaimedCompleteSource(IC.ContextSource):
            coverage: str = 'complete'

        with self.assertRaises(ValueError):
            self.capture([ClaimedCompleteSource('owner-rules', self.root, 'CLAUDE.md')])


if __name__ == '__main__':
    unittest.main()
