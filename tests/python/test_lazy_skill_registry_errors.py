"""A lazy skill lookup without a task scope must let registry errors through.

The adaptive context reads an exception as "fall back to the old skill router". Turning a
passing `database is locked` into an empty selection instead would wipe the whole skill index
for that turn. Only a lookup bound to a task scope may answer empty on a storage error, and that
kind never touches the disk anyway.
"""

import _paths  # noqa: F401

import sqlite3
import tempfile
import unittest
from pathlib import Path

from lazy_skill_runtime import LazySkillSource

REPORT_SKILL = '---\nname: report\ndescription: Monthly report\n---\nBody.\n'


class BusyRegistry:
    """A registry where every call fails the way a busy SQLite file does."""

    def fail_busy(self, *args, **kwargs) -> None:
        raise sqlite3.OperationalError('database is locked')

    refresh_skills = revision = search = fail_busy


def write_skill(brain, slug, text):
    skill_file = Path(brain) / 'skills' / slug / 'SKILL.md'
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(text, encoding='utf-8')


class LookupWithoutScopeTests(unittest.TestCase):
    def test_registry_error_reaches_the_caller_so_it_can_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as brain:
            write_skill(brain, 'report', REPORT_SKILL)
            lookup = LazySkillSource(BusyRegistry())
            with self.assertRaises(sqlite3.Error):
                lookup.resolve(brain, 'use the report skill')


if __name__ == '__main__':
    unittest.main()
