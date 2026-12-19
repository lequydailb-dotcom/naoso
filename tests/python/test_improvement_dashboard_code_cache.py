"""The dashboard may reuse compiled code, but never a cached 'file readable' or 'matches' answer.

Each verification must still read the live source file and compare it to the running
function; only the compile step of byte-identical source is allowed to be skipped.
"""

from _paths import ROOT, SERVER  # noqa: F401

import builtins
import os
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

# The dashboard module reads these paths at import time, so point them at a scratch
# folder before importing it.
_SCRATCH = Path(tempfile.mkdtemp(prefix='dc-'))
_PATH_VARIABLES = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'BRAIN_PATH': 'brain',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'SOURCES_PATH': 'sources',
    'NAOTA_SESSIONS_DB': 'sessions.db',
}
for variable, leaf in _PATH_VARIABLES.items():
    os.environ[variable] = str(_SCRATCH / leaf)

import improvement_trial_dashboard as D

PUBLIC_SOURCE = b'def read_public():\n    return 1\n'
EDITED_SOURCE = b'def read_public():\n    return 2\n'
CACHE_LIMIT = 32


def counting_compiles():
    return patch.object(D, 'compile', wraps=builtins.compile, create=True)


class CompiledSourceCacheTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(D, '_SERVER', self.root))
        self.module = self.make_module('_public_cache_test')

    def make_module(self, name):
        """Write a tiny module under the fake server folder and register it as imported."""
        source_file = self.root / (name + '.py')
        source_file.write_bytes(PUBLIC_SOURCE)
        module = types.ModuleType(name)
        module.__file__ = str(source_file)
        code = compile(PUBLIC_SOURCE, str(source_file), 'exec', dont_inherit=True)
        exec(code, module.__dict__)
        self.patches.enter_context(patch.dict(sys.modules, {name: module}))
        return module

    def verify(self, module=None):
        target = self.module if module is None else module
        D._verified_function(
            target.read_public, target, 'read_public', {}, 'runtime_source_changed'
        )

    def test_fresh_scans_read_source_twice_but_compile_identical_bytes_once(self):
        with (
            counting_compiles() as compiles,
            patch.object(D, '_read_stable', wraps=D._read_stable) as reads,
        ):
            self.verify()
            self.verify()
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(
            compiles.call_count,
            1,
            'Identical public source must not compile again on the next scan',
        )

    def test_same_mtime_and_size_modified_bytes_do_not_reuse_old_code(self):
        self.verify()
        source_file = Path(self.module.__file__)
        original = source_file.stat()
        # Same length edit, then put the old timestamps back: only the bytes differ.
        source_file.write_bytes(source_file.read_bytes().replace(b'return 1', b'return 2'))
        os.utime(source_file, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(source_file.stat().st_size, original.st_size)
        self.assertEqual(source_file.stat().st_mtime_ns, original.st_mtime_ns)
        with self.assertRaises(ValueError):
            self.verify()

    def test_warm_compile_does_not_cache_live_function_match(self):
        self.verify()
        # Swap the running function's code; the file on disk is unchanged.
        edited = compile(EDITED_SOURCE, self.module.__file__, 'exec', dont_inherit=True)
        self.module.read_public.__code__ = next(
            constant for constant in edited.co_consts if isinstance(constant, types.CodeType)
        )
        with self.assertRaises(ValueError):
            self.verify()

    def test_warm_compile_still_requires_actual_readable_regular_source_file_path(self):
        self.verify()
        source_file = Path(self.module.__file__)
        source_file.unlink()
        with self.assertRaises(ValueError):
            self.verify()
        # A directory with the same name is not a source file either.
        source_file.mkdir()
        with self.assertRaises(ValueError):
            self.verify()

    def test_concurrent_fresh_reads_compile_one_immutable_source_tuple(self):
        start_together = threading.Barrier(2)

        def verify_in_thread(_worker):
            start_together.wait()
            self.verify()

        with counting_compiles() as compiles, ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(verify_in_thread, (1, 2)))
        self.assertEqual(compiles.call_count, 1)

    def test_cache_retains_at_most_32_file_paths_and_eviction_recompiles(self):
        cache = getattr(D, '_COMPILED_CODE_CACHE', None)
        self.assertIsNotNone(cache, 'Bounded compile cache is absent')
        oldest = self.make_module('_public_cache_first')
        self.verify(oldest)
        # One more module than the cache holds pushes the oldest entry out.
        for index in range(CACHE_LIMIT + 1):
            self.verify(self.make_module('_public_cache_' + str(index)))
        self.assertLessEqual(len(cache), 32)
        with counting_compiles() as compiles:
            self.verify(oldest)
        self.assertEqual(compiles.call_count, 1)


if __name__ == '__main__':
    unittest.main()
