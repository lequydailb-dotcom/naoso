"""The ancestry link check has to treat the test temp folder the same way on every OS.

Improvement assets are refused when any folder above them is a symlink. On macOS the temp folder
lives under /var, which is a link to /private/var, so `_paths` resolves it before tests run.
Here the resolved folder must pass and a link planted on purpose must still be refused.
"""

from _paths import ROOT, SERVER  # noqa: F401

import os
import tempfile
import unittest
from pathlib import Path

from improvement_blobs import AssetUnavailable, check_ancestry


def fresh_scratch():
    return Path(tempfile.mkdtemp(prefix='syslink-'))


class AncestryLinkTests(unittest.TestCase):
    def test_a_file_under_the_resolved_temp_folder_passes(self):
        check_ancestry(fresh_scratch() / 'brain' / 'file.md')

    @unittest.skipIf(os.name == 'nt', 'symlinks need extra rights on Windows')
    def test_a_file_behind_a_planted_symlink_is_refused(self):
        scratch = fresh_scratch()
        real_dir = scratch / 'real'
        real_dir.mkdir()
        link_dir = scratch / 'link'
        link_dir.symlink_to(real_dir, target_is_directory=True)
        self.assertRaises(AssetUnavailable, check_ancestry, link_dir / 'file.md')


if __name__ == '__main__':
    unittest.main()
