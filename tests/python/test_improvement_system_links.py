"""Link checks must judge the test temp folder identically on every operating system.

The self-improvement asset code rejects any path whose ancestry contains a symlink. macOS parks its
temp folder under /var, which is itself a link to /private/var, so `_paths` resolves that folder up
front. These tests confirm the resolved folder is accepted while a link we create on purpose is not.
"""

from _paths import ROOT, SERVER  # noqa: F401

import os
import tempfile
import unittest
from pathlib import Path

from improvement_blobs import AssetUnavailable, check_ancestry


class TestTempFolderLinks(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='syslink-'))

    def test_resolved_temp_folder_is_accepted(self):
        check_ancestry(self.root / 'brain' / 'file.md')

    @unittest.skipIf(os.name == 'nt', 'symlinks need extra rights on Windows')
    def test_planted_symlink_is_rejected(self):
        target_dir = self.root / 'real'
        target_dir.mkdir()
        symlinked_dir = self.root / 'link'
        symlinked_dir.symlink_to(target_dir, target_is_directory=True)
        with self.assertRaises(AssetUnavailable):
            check_ancestry(symlinked_dir / 'file.md')


if __name__ == '__main__':
    unittest.main()
