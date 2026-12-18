"""Capturing an owner's skill or agent file: read only, byte for byte, and wary of ownership.

Anything that is not plainly the owner's own canonical file (system, locked, pack-managed,
legacy mirror, linked folder) must be refused rather than captured.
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

# The module reads these folders at import time, so they point into a scratch root first.
SCRATCH = Path(tempfile.mkdtemp(prefix='imp-assets-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
os.environ['BRAINS_DIR'] = str(SCRATCH / 'brains')
os.environ['OBSIDIAN_VAULT_PATH'] = str(SCRATCH / 'vault')

if importlib.util.find_spec('improvement_assets'):
    import improvement_assets as assets
else:
    assets = None

# CRLF on purpose: capture must hand back the exact bytes, not a normalized copy.
SKILL_BYTES = b'---\r\nname: report\r\ndescription: Make a report\r\n---\r\nOwner content.\r\n'
UNSAFE_SLUGS = (
    '../report',
    'report/file',
    'report\\file',
    'C:report',
    '\\report',
    '//host/share',
    'CON',
    'Report',
)


class ImprovementAssetTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(assets, 'Canonical guarded capture is not implemented')
        self.brain = Path(tempfile.mkdtemp(prefix='brain-', dir=SCRATCH))
        self.pack_state = SCRATCH / 'packs-state'
        self.skill_file = self.brain / 'skills' / 'report' / 'SKILL.md'
        self.skill_file.parent.mkdir(parents=True)
        self.skill_file.write_bytes(SKILL_BYTES)

    def capture(self, kind='skill', slug='report'):
        self.assertIn('agent_identity', inspect.signature(assets.capture_source).parameters)
        return assets.capture_source(
            self.brain,
            kind,
            slug,
            pack_state_dir=self.pack_state,
            agent_identity=lambda: 'host-agent-editor',
        )

    def assert_refused(self, **target):
        with self.assertRaises(assets.SourceError):
            self.capture(**target)

    def write_legacy_mirror(self):
        mirror = self.brain / '.claude' / 'skills' / 'report' / 'SKILL.md'
        mirror.parent.mkdir(parents=True)
        mirror.write_bytes(SKILL_BYTES)

    # What a good capture looks like

    def test_capture_does_not_normalize_or_write_owner_content(self):
        source, content = self.capture()
        self.assertEqual(content, SKILL_BYTES)
        self.assertEqual(source.source_hash, hashlib.sha256(SKILL_BYTES).hexdigest())
        self.assertEqual(source.protected_hash, source.source_hash)
        self.assertEqual(source.ownership, 'user_protected')
        self.assertEqual(source.canonical_ref, 'skills/report/SKILL.md')
        # Nothing on disk may change, and no private folder may appear.
        self.assertEqual(self.skill_file.read_bytes(), SKILL_BYTES)
        self.assertFalse((self.brain / '.naota').exists())

    def test_agent_capture_uses_only_canonical_file(self):
        agent_file = self.brain / 'agents' / 'editor.md'
        agent_file.parent.mkdir()
        agent_file.write_bytes(b'---\nname: Editor\n---\nKeep all owner rules.\n')
        source, content = self.capture('agent', 'editor')
        self.assertEqual(source.kind, 'agent')
        self.assertEqual(source.agent_key, 'host-agent-editor')
        self.assertEqual(source.canonical_ref, 'agents/editor.md')
        self.assertEqual(content, agent_file.read_bytes())

    def test_same_size_timestamp_preserved_edit_has_new_hash(self):
        before, _ = self.capture()
        original_stat = self.skill_file.stat()
        # Same length, same timestamps: only hashing the bytes can notice this edit.
        self.skill_file.write_bytes(SKILL_BYTES.replace(b'Owner', b'Other'))
        os.utime(self.skill_file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        after, _ = self.capture()
        self.assertNotEqual(before.source_hash, after.source_hash)

    # Where the file lives

    def test_canonical_disabled_shadows_enabled_legacy_mirror(self):
        disabled = self.brain / 'skills' / '.disabled' / 'report'
        disabled.parent.mkdir(parents=True)
        self.skill_file.parent.rename(disabled)
        self.write_legacy_mirror()
        self.assert_refused()

    def test_legacy_only_skill_is_not_treated_as_user_canonical(self):
        self.skill_file.unlink()
        self.write_legacy_mirror()
        self.assert_refused()

    def test_invalid_slugs_and_windows_path_forms_are_rejected(self):
        for slug in UNSAFE_SLUGS:
            with self.subTest(slug=slug), self.assertRaises(assets.SourceError):
                self.capture(slug=slug)

    def test_linked_source_directory_is_blocked(self):
        outside = self.brain / 'outside'
        outside.mkdir()
        (outside / 'SKILL.md').write_bytes(SKILL_BYTES)
        link = self.brain / 'skills' / 'linked'
        if os.name == 'nt':
            # Windows needs a junction (a reparse point) rather than a symlink.
            mklink = ['cmd', '/c', 'mklink', '/J', str(link), str(outside)]
            created = subprocess.run(mklink, capture_output=True)
            self.assertEqual(
                created.returncode, 0, 'A junction is required to verify Windows reparse protection'
            )
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assert_refused(slug='linked')

    # Who owns the file

    def test_system_and_locked_sources_are_blocked(self):
        with patch('system_sync.is_system_skill', return_value=True):
            self.assert_refused()
        locked = SKILL_BYTES.replace(b'name: report', b'name: report\r\nlearn_lock: true')
        self.skill_file.write_bytes(locked)
        self.assert_refused()

    def test_pack_managed_source_is_blocked_even_later_owner_edit(self):
        self.pack_state.mkdir(parents=True, exist_ok=True)
        # A pack once installed this skill; the owner edited it later, so its hash moved on.
        installed_item = {
            'duong': str(self.skill_file.parent),
            'hash': 'previous-version',
            'loai': 'skills',
            'slug': 'report',
        }
        state_file = self.pack_state / f'pack-{self.brain.name}.json'
        state_file.write_text(
            json.dumps({'brain': str(self.brain), 'items': {'skills/report': installed_item}})
        )
        self.assert_refused()
        state_file.unlink()

    # Content limits

    def test_oversized_and_invalid_utf8_sources_are_not_truncated(self):
        for bad_content in (b'x' * (assets.MAX_ASSET_BYTES + 1), b'\xffnot-utf8'):
            self.skill_file.write_bytes(bad_content)
            self.assert_refused()


if __name__ == '__main__':
    unittest.main()
