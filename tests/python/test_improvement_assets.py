"""Reading an owner's skill or agent file for improvement: exact bytes, no writes, strict ownership.

A file is only captured when it is clearly the owner's own canonical copy. System skills, locked
files, files a pack installed, legacy mirrors and linked folders are all refused instead.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import inspect
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# improvement_assets resolves these folders when it is imported, so aim them at a scratch tree now.
SANDBOX = Path(tempfile.mkdtemp(prefix='imp-assets-'))
os.environ['NAOTA_STATE_DIR'] = str(SANDBOX / 'state')
os.environ['BRAINS_DIR'] = str(SANDBOX / 'brains')
os.environ['OBSIDIAN_VAULT_PATH'] = str(SANDBOX / 'vault')

assets = None
if importlib.util.find_spec('improvement_assets'):
    import improvement_assets as assets

# The line endings are CRLF deliberately: a capture has to return these bytes exactly, not a
# normalised copy.
OWNER_SKILL = b'---\r\nname: report\r\ndescription: Make a report\r\n---\r\nOwner content.\r\n'
# Slugs that try to escape the folder or lean on Windows path rules, plus a wrong-case name.
HOSTILE_SLUGS = (
    '../report',
    'report/file',
    'report\\file',
    'C:report',
    '\\report',
    '//host/share',
    'CON',
    'Report',
)


def make_junction(link, target):
    """Windows has no unprivileged symlink for folders, so use a junction (a reparse point)."""
    command = ['cmd', '/c', 'mklink', '/J', str(link), str(target)]
    return subprocess.run(command, capture_output=True).returncode


class CaptureSourceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(assets, 'Canonical guarded capture is not implemented')
        self.brain = Path(tempfile.mkdtemp(prefix='brain-', dir=SANDBOX))
        self.pack_state = SANDBOX / 'packs-state'
        self.skill_path = self.brain / 'skills' / 'report' / 'SKILL.md'
        self.skill_path.parent.mkdir(parents=True)
        self.skill_path.write_bytes(OWNER_SKILL)

    def capture(self, kind='skill', slug='report'):
        accepted = inspect.signature(assets.capture_source).parameters
        self.assertIn('agent_identity', accepted)
        return assets.capture_source(
            self.brain,
            kind,
            slug,
            pack_state_dir=self.pack_state,
            agent_identity=lambda: 'host-agent-editor',
        )

    def expect_refusal(self, **target):
        with self.assertRaises(assets.SourceError):
            self.capture(**target)

    def add_legacy_mirror(self):
        mirror = self.brain / '.claude' / 'skills' / 'report' / 'SKILL.md'
        mirror.parent.mkdir(parents=True)
        mirror.write_bytes(OWNER_SKILL)

    # A successful capture.

    def test_skill_bytes_come_back_untouched_and_nothing_is_written(self):
        source, content = self.capture()
        digest = hashlib.sha256(OWNER_SKILL).hexdigest()
        self.assertEqual(content, OWNER_SKILL)
        self.assertEqual(source.source_hash, digest)
        self.assertEqual(source.protected_hash, source.source_hash)
        self.assertEqual(source.ownership, 'user_protected')
        self.assertEqual(source.canonical_ref, 'skills/report/SKILL.md')
        # The owner's file stays as it was, and no private .naota folder gets created.
        self.assertEqual(self.skill_path.read_bytes(), OWNER_SKILL)
        self.assertFalse((self.brain / '.naota').exists())

    def test_agent_is_read_from_its_canonical_file_only(self):
        agent_path = self.brain / 'agents' / 'editor.md'
        agent_path.parent.mkdir()
        agent_path.write_bytes(b'---\nname: Editor\n---\nKeep all owner rules.\n')
        source, content = self.capture('agent', 'editor')
        self.assertEqual(source.kind, 'agent')
        self.assertEqual(source.agent_key, 'host-agent-editor')
        self.assertEqual(source.canonical_ref, 'agents/editor.md')
        self.assertEqual(content, agent_path.read_bytes())

    def test_edit_with_same_size_and_times_still_changes_the_hash(self):
        first, _ = self.capture()
        stat_before = self.skill_path.stat()
        # The new text has the same length and the timestamps are put back, so only a hash of
        # the bytes can tell the two versions apart.
        self.skill_path.write_bytes(OWNER_SKILL.replace(b'Owner', b'Other'))
        os.utime(self.skill_path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
        second, _ = self.capture()
        self.assertNotEqual(first.source_hash, second.source_hash)

    # Location of the file.

    def test_disabled_canonical_copy_wins_over_an_enabled_mirror(self):
        disabled_dir = self.brain / 'skills' / '.disabled' / 'report'
        disabled_dir.parent.mkdir(parents=True)
        self.skill_path.parent.rename(disabled_dir)
        self.add_legacy_mirror()
        self.expect_refusal()

    def test_a_skill_that_exists_only_as_a_mirror_is_refused(self):
        self.skill_path.unlink()
        self.add_legacy_mirror()
        self.expect_refusal()

    def test_hostile_slugs_are_refused(self):
        for slug in HOSTILE_SLUGS:
            with self.subTest(slug=slug), self.assertRaises(assets.SourceError):
                self.capture(slug=slug)

    def test_a_linked_skill_folder_is_refused(self):
        target = self.brain / 'outside'
        target.mkdir()
        (target / 'SKILL.md').write_bytes(OWNER_SKILL)
        link = self.brain / 'skills' / 'linked'
        if os.name == 'nt':
            self.assertEqual(
                make_junction(link, target),
                0,
                'A junction is required to verify Windows reparse protection',
            )
        else:
            link.symlink_to(target, target_is_directory=True)
        self.expect_refusal(slug='linked')

    # Ownership of the file.

    def test_system_skills_and_locked_skills_are_refused(self):
        with patch('system_sync.is_system_skill', return_value=True):
            self.expect_refusal()
        self.skill_path.write_bytes(
            OWNER_SKILL.replace(b'name: report', b'name: report\r\nlearn_lock: true')
        )
        self.expect_refusal()

    def test_a_pack_installed_skill_stays_refused_after_the_owner_edits_it(self):
        self.pack_state.mkdir(parents=True, exist_ok=True)
        # The pack ledger records an older hash: a pack put the skill here and the owner has
        # edited it since. It still belongs to the pack.
        ledger_entry = {
            'duong': str(self.skill_path.parent),
            'hash': 'previous-version',
            'loai': 'skills',
            'slug': 'report',
        }
        ledger = self.pack_state / f'pack-{self.brain.name}.json'
        ledger.write_text(
            json.dumps({'brain': str(self.brain), 'items': {'skills/report': ledger_entry}})
        )
        self.expect_refusal()
        ledger.unlink()

    # Size and encoding.

    def test_too_large_or_non_utf8_content_is_refused_not_cut_short(self):
        too_large = b'x' * (assets.MAX_ASSET_BYTES + 1)
        for content in (too_large, b'\xffnot-utf8'):
            self.skill_path.write_bytes(content)
            self.expect_refusal()


if __name__ == '__main__':
    unittest.main()
