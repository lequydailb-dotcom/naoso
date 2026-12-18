"""Shard split of tests/run.py: every test lands in exactly one shard, and the split is stable.

    python tests/run.py run_chia_nhom

CI spreads the Python tests over two runners (`--shard i/2`). If the split drops a file, that test
simply never runs and CI still shows green, so this canary probes those gaps directly, using the
real list of test files in the repo rather than a made-up one.
"""

from _paths import ROOT  # noqa: E402
import importlib.util
import unittest


def _load_runner():
    # tests/run.py is a script, not a package module, so load it from its path.
    spec = importlib.util.spec_from_file_location('naota_tests_run', ROOT / 'tests' / 'run.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


def repo_test_files():
    return sorted(path.name for path in runner.PY_DIR.glob('test_*.py'))


def flatten(shards):
    return [name for shard in shards for name in shard]


class ShardSplit(unittest.TestCase):
    def test_real_list_has_no_gap_and_no_duplicate(self):
        names = repo_test_files()
        self.assertGreater(len(names), 100, 'quét thư mục test ra quá ít file, sai đường dẫn?')
        timings = runner.doc_thoi_gian()
        for shard_count in (1, 2, 3, 4):
            shards = runner.chia_nhom(names, shard_count, timings)
            merged = flatten(shards)
            self.assertEqual(sorted(merged), names)
            self.assertEqual(len(merged), len(set(merged)))
            self.assertTrue(all(shards))

    def test_untimed_new_file_lands_in_one_shard(self):
        newcomer = 'test_zz_moi_tinh.py'
        shards = runner.chia_nhom(repo_test_files() + [newcomer], 2, runner.doc_thoi_gian())
        self.assertEqual(sum(shard.count(newcomer) for shard in shards), 1)

    def test_split_ignores_input_order(self):
        names = repo_test_files()
        timings = runner.doc_thoi_gian()
        forward = runner.chia_nhom(names, 2, timings)
        backward = runner.chia_nhom(list(reversed(names)), 2, timings)
        self.assertEqual(forward, backward)

    def test_heaviest_first_balances_seconds(self):
        seconds = {'a.py': 100, 'b.py': 60, 'c.py': 50, 'd.py': 10}
        shards = runner.chia_nhom(list(seconds), 2, seconds)
        self.assertEqual(shards, [['a.py', 'd.py'], ['b.py', 'c.py']])

    def test_bad_input_raises(self):
        bad_calls = (
            ([], 2),
            (['a.py', 'a.py'], 2),
            (['a.py'], 2),  # one file cannot fill two shards
            (['a.py'], 0),
        )
        for names, shard_count in bad_calls:
            with self.assertRaises(ValueError):
                runner.chia_nhom(names, shard_count, {})

    def test_solo_list_names_real_files(self):
        # A timing test renamed without updating CHAY_RIENG would quietly rejoin the shared pool
        # and turn red for no real reason.
        self.assertEqual(sorted(runner.CHAY_RIENG - set(repo_test_files())), [])

    def test_argument_parsing(self):
        parsed = runner.doc_tham_so(['--py', '--shard', '2/2', '--jobs=4', '-v', 'zalo'])
        picked = (parsed['shard'], parsed['jobs'], parsed['py'], parsed['ver'], parsed['loc'])
        self.assertEqual(picked, ((2, 2), 4, True, True, ['zalo']))
        rejected = (['--shard', '3/2'], ['--shard', '0/2'], ['--jobs', '0'], ['--jobs'], ['--la'])
        for argv in rejected:
            with self.assertRaises(ValueError, msg=argv):
                runner.doc_tham_so(argv)


if __name__ == '__main__':
    unittest.main()
