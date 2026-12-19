"""Compiled code may be reused by the dashboard; a cached 'readable' or 'matches' verdict may not.

Every check has to read the live source file again and compare it with the running function.
The only thing allowed to be skipped is compiling source whose bytes are identical.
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

# Importing the dashboard stable_reads these paths, so they must point at a throwaway folder first.
_TMP = Path(tempfile.mkdtemp(prefix='dc-'))
os.environ.update(
    NAOTA_STATE_DIR=str(_TMP / 'state'),
    BRAINS_DIR=str(_TMP / 'brains'),
    BRAIN_PATH=str(_TMP / 'brain'),
    OBSIDIAN_VAULT_PATH=str(_TMP / 'vault'),
    SOURCES_PATH=str(_TMP / 'sources'),
    NAOTA_SESSIONS_DB=str(_TMP / 'sessions.db'),
)

import improvement_trial_dashboard as dashboard  # noqa: E402

ORIGINAL = b'def read_public():\n    return 1\n'
CHANGED = b'def read_public():\n    return 2\n'
CACHE_SIZE = 32


def build(source, filename):
    return compile(source, filename, 'exec', dont_inherit=True)


def count_compiles():
    return patch.object(dashboard, 'compile', wraps=builtins.compile, create=True)


class CompiledSourceCacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.exits = ExitStack()
        self.addCleanup(self.exits.close)
        self.exits.enter_context(patch.object(dashboard, '_SERVER', self.root))
        self.module = self.fake_module('_public_cache_test')

    def fake_module(self, name):
        """A tiny module written under the fake server folder and listed as imported."""
        src = self.root / f'{name}.py'
        src.write_bytes(ORIGINAL)
        made = types.ModuleType(name)
        made.__file__ = str(src)
        exec(build(ORIGINAL, str(src)), made.__dict__)
        self.exits.enter_context(patch.dict(sys.modules, {name: made}))
        return made

    def check(self, module=None):
        mod = module or self.module
        dashboard._verified_function(
            mod.read_public, mod, 'read_public', {}, 'runtime_source_changed'
        )

    def source(self):
        return Path(self.module.__file__)

    def test_two_fresh_checks_read_twice_and_compile_the_same_bytes_once(self):
        spy_reads = patch.object(dashboard, '_read_stable', wraps=dashboard._read_stable)
        with count_compiles() as compiled, spy_reads as stable_reads:
            self.check()
            self.check()
        self.assertEqual(stable_reads.call_count, 2)
        self.assertEqual(
            compiled.call_count,
            1,
            'Identical public source must not compile again on the next scan',
        )

    def test_changed_bytes_with_the_same_size_and_mtime_are_not_served_old_code(self):
        self.check()
        src = self.source()
        old_stat = src.stat()
        # Edit without changing the length, then restore the timestamps: only the bytes differ.
        src.write_bytes(src.read_bytes().replace(b'return 1', b'return 2'))
        os.utime(src, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        after = src.stat()
        self.assertEqual(after.st_size, old_stat.st_size)
        self.assertEqual(after.st_mtime_ns, old_stat.st_mtime_ns)
        self.assertRaises(ValueError, self.check)

    def test_a_warm_compile_never_caches_that_the_live_function_matches(self):
        self.check()
        # The file stays as it is while the running function gets new code.
        changed = build(CHANGED, self.module.__file__)
        inner = [c for c in changed.co_consts if isinstance(c, types.CodeType)]
        self.module.read_public.__code__ = inner[0]
        self.assertRaises(ValueError, self.check)

    def test_a_warm_compile_still_needs_a_real_readable_source_file(self):
        self.check()
        src = self.source()
        src.unlink()
        self.assertRaises(ValueError, self.check)
        # A folder under the same name does not count as a source file.
        src.mkdir()
        self.assertRaises(ValueError, self.check)

    def test_parallel_fresh_checks_compile_the_shared_source_once(self):
        barrier = threading.Barrier(2)

        def worker(_n):
            barrier.wait()
            self.check()

        with count_compiles() as compiled, ThreadPoolExecutor(2) as pool:
            for _ in pool.map(worker, (1, 2)):
                pass
        self.assertEqual(compiled.call_count, 1)

    def test_the_cache_keeps_at_most_32_paths_and_recompiles_what_it_dropped(self):
        cache = getattr(dashboard, '_COMPILED_CODE_CACHE', None)
        self.assertIsNotNone(cache, 'Bounded compile cache is absent')
        first = self.fake_module('_public_cache_first')
        self.check(first)
        # Checking one module more than the cache can hold evicts the first entry.
        for n in range(CACHE_SIZE + 1):
            self.check(self.fake_module(f'_public_cache_{n}'))
        self.assertLessEqual(len(cache), CACHE_SIZE)
        with count_compiles() as compiled:
            self.check(first)
        self.assertEqual(compiled.call_count, 1)


if __name__ == '__main__':
    unittest.main()
