"""A disabled skill stays disabled everywhere: the router, the hub tool and the warm lazy cache.

A skill can exist in several folders at once (skills/, .claude/skills/, .agents/), each with an
optional `.disabled` subfolder. When the owner disables the canonical copy, an old mirror in a
lower-priority folder must not quietly take over.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

# The imported modules read these at import time, so point them at a throwaway state first.
_IMPORT_STATE = tempfile.TemporaryDirectory(prefix='skill-state-import-')
_import_root = Path(_IMPORT_STATE.name)
os.environ['NAOTA_STATE_DIR'] = _IMPORT_STATE.name
os.environ['BRAIN_PATH'] = str(_import_root / 'brain')
os.environ['BRAINS_DIR'] = str(_import_root / 'brains')

import skill_router
import skill_usage
from capability_registry import CapabilityRegistry
from lazy_skill_runtime import LazySkillSource
import mcp_hub

SLUG = 'reconcile'
FRONT_MATTER = '---\nname: reconcile\ndescription: Reconcile authorized amount rows.\n---\n'


class DisabledSkillState(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix='skill-source-state-')
        self.addCleanup(workspace.cleanup)
        self.brain = Path(workspace.name)

    def place_skill(self, folder, body_marker):
        """Write SKILL.md for SLUG under `folder`; the marker tells copies apart."""
        skill_file = self.brain / folder / SLUG / 'SKILL.md'
        skill_file.parent.mkdir(parents=True, exist_ok=True)
        skill_file.write_bytes((FRONT_MATTER + body_marker).encode())
        return skill_file

    def place_all(self, *copies):
        for folder, marker in copies:
            self.place_skill(folder, marker)

    def move_to_disabled(self, canonical_file):
        target = self.brain / 'skills/.disabled' / SLUG
        target.parent.mkdir(parents=True, exist_ok=True)
        canonical_file.parent.rename(target)

    def assert_skill_off(self):
        self.assertIsNone(skill_router.resolve_skill_file(self.brain, SLUG))
        self.assertEqual(skill_router.list_enabled_meta(self.brain), [])
        self.assertEqual(skill_router.list_skill_manifests(self.brain), [])
        listed = skill_router.list_skills(self.brain)
        self.assertEqual(len(listed), 1)
        self.assertFalse(listed[0]['enabled'])

    def test_disabled_canonical_hides_live_mirrors(self):
        self.place_all(
            ('skills/.disabled', 'OWNER_DISABLED'),
            ('.claude/skills', 'STALE_CLAUDE'),
            ('.agents', 'STALE_LEGACY'),
        )
        self.assert_skill_off()

    def test_enabled_and_disabled_in_same_folder_means_off(self):
        self.place_all(
            ('skills', 'ENABLED_COLLISION'),
            ('skills/.disabled', 'OWNER_DISABLED'),
            ('.claude/skills', 'STALE_CLAUDE'),
        )
        self.assert_skill_off()

    def test_disabled_claude_copy_hides_legacy_copy(self):
        self.place_all(
            ('.claude/skills/.disabled', 'OWNER_DISABLED'),
            ('.agents', 'STALE_LEGACY'),
        )
        self.assert_skill_off()

    def test_legacy_collision_matches_manifests(self):
        self.place_all(
            ('.agents', 'ENABLED_COLLISION'),
            ('.agents/.disabled', 'OWNER_DISABLED'),
        )
        self.assert_skill_off()

    def test_priority_order_and_legacy_fallback_still_work(self):
        # Added from lowest to highest priority: each new copy must win over the previous ones.
        for folder, marker in (
            ('.agents', 'LEGACY'),
            ('.claude/skills', 'CLAUDE'),
            ('skills', 'CANONICAL'),
        ):
            written = self.place_skill(folder, marker)
            self.assertEqual(skill_router.resolve_skill_file(self.brain, SLUG), written)
            self.assertEqual(skill_router.list_enabled_meta(self.brain)[0]['source'], folder)
        self.assertIsNone(skill_router.resolve_skill_file(self.brain, '../reconcile'))

    def test_hub_tool_refuses_stale_mirror_and_counts_no_use(self):
        canonical = self.place_skill('skills', 'CANONICAL')
        self.place_skill('.claude/skills', 'STALE_CLAUDE')
        _, hub_routes = mcp_hub._builtin_tools('auto', str(self.brain))
        use_skill = hub_routes['naota_use_skill']['call']

        def call_tool():
            return asyncio.run(use_skill({'name': SLUG}))

        def use_count():
            return skill_usage.read_usage(self.brain)[SLUG]['use_count']

        self.assertIn('CANONICAL', call_tool())
        self.assertEqual(use_count(), 1)
        self.move_to_disabled(canonical)
        answer = call_tool()
        self.assertTrue(answer.startswith('ERROR'), answer)
        self.assertNotIn('STALE_CLAUDE', answer)
        self.assertEqual(use_count(), 1)

    def test_warm_lazy_cache_drops_disabled_canonical(self):
        canonical = self.place_skill('skills', 'CANONICAL')
        self.place_skill('.claude/skills', 'STALE_CLAUDE')
        registry = CapabilityRegistry(self.brain / 'state')
        self.addCleanup(registry.close)
        lazy = LazySkillSource(registry)

        warm = lazy.resolve(self.brain, 'reconcile')
        self.assertEqual(warm.action, 'load')
        self.assertIn('CANONICAL', warm.context_item.content)

        self.move_to_disabled(canonical)
        after_disable = lazy.resolve(self.brain, 'reconcile')
        self.assertNotEqual(after_disable.action, 'load')
        self.assertIsNone(after_disable.context_item)
        self.assertEqual(lazy.refresh(self.brain)['manifest_count'], 0)


if __name__ == '__main__':
    unittest.main()
