"""A storage error in the skill registry must reach the caller of an unscoped lazy lookup.

The adaptive context treats an exception as the signal to fall back to the older skill router.
If a brief `database is locked` were swallowed and turned into an empty pick, that turn would
lose its entire skill index. Only lookups tied to a task scope may answer empty on a storage
error, and those never read the disk in the first place.
"""

import _paths  # noqa: F401

import sqlite3
import tempfile
import unittest
from pathlib import Path

from lazy_skill_runtime import LazySkillSource

SKILL_MARKDOWN = '---\nname: report\ndescription: Monthly report\n---\nBody.\n'


class LockedRegistry:
    """Stands in for a registry whose SQLite file is held by another writer."""

    def _locked(self, *args, **kwargs) -> None:
        raise sqlite3.OperationalError('database is locked')

    refresh_skills = _locked
    revision = _locked
    search = _locked


class UnscopedLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.brain = scratch.name
        skill_dir = Path(self.brain, 'skills', 'report')
        skill_dir.mkdir(parents=True)
        (skill_dir / 'SKILL.md').write_text(SKILL_MARKDOWN, encoding='utf-8')

    def test_locked_registry_raises_so_the_caller_can_use_the_old_router(self) -> None:
        source = LazySkillSource(LockedRegistry())
        with self.assertRaises(sqlite3.Error):
            source.resolve(self.brain, 'use the report skill')


if __name__ == '__main__':
    unittest.main()
