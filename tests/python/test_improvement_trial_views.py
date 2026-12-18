"""What the owner sees when reading a trial's status.

The view is built only from evidence already stored. It never refreshes live usage, never leaks
private answers or checker notes, and treats a damaged result as unavailable rather than absent.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import hashlib
import json
import unittest
from unittest.mock import patch

import test_improvement_trial_results as fixtures
import improvement_store as IM
from resonance_store import Principal

if importlib.util.find_spec('improvement_trial_views'):
    import improvement_trial_views as views
else:
    views = None

HIDDEN_WHILE_RESERVED = (
    'cli_path',
    'synthetic-unused-cli',
    'private-answer',
    'source_ref',
    'deadline_at',
)
HIDDEN_WHEN_FINISHED = (
    'private-answer',
    'output_manifest',
    'live_guard',
    'capability_hash',
    'evidence',
)
CONFIDENTIAL_NOTE = 'Private expected result and owner-only checker explanation'


def _file_digests(root):
    return {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob('*')
        if path.is_file()
    }


def _without_shm(digests):
    return {path: digest for path, digest in digests.items() if not path.name.endswith('-shm')}


class TrialViewTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(views, 'Cold safe trial views are missing')
        self.results_case = fixtures.TrialResultTests()
        self.results_case.setUp()
        self.addCleanup(self.results_case.doCleanups)
        self.store_case = self.results_case.f
        self.owner = self.store_case.owner
        self.assets = self.store_case.assets

    def _existing_store(self):
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def _finished_trial(self, **staging):
        trial, token, _ = self.results_case.staged(**staging)
        self.results_case.finish(trial, token)
        return trial

    def _assert_absent(self, words, view):
        serialized = json.dumps(view)
        for word in words:
            self.assertNotIn(word, serialized)

    def _rewrite_result_pointer(self, field, value):
        with self.assets.store._conn() as conn:
            pointer = json.loads(
                conn.execute('SELECT result_json FROM improvement_trial_attempts').fetchone()[0]
            )
            pointer[field] = value
            conn.execute(
                'UPDATE improvement_trial_attempts SET result_json=?', (json.dumps(pointer),)
            )

    def test_reserved_status_has_actual_ledger_and_unknown_usage_without_sources(self):
        trial = self.store_case.reserve()
        existing = self._existing_store()
        with (
            patch('improvement_usage.trial_usage', side_effect=AssertionError('No usage refresh')),
            patch(
                'usage_index.improvement_events', side_effect=AssertionError('No index ingestion')
            ),
        ):
            view = views.read_trial(existing, self.owner, trial['trial_id'])
        self.assertEqual(view['status'], 'reserved')
        self.assertEqual(view['attempts'][0]['call_id'], trial['attempts'][0]['call_id'])
        self.assertIsNone(view['attempts'][0]['engine_at'])
        # Nothing has run, so usage is genuinely unknown rather than zero.
        self.assertIsNone(view['usage']['requests'])
        self.assertIsNone(view['usage']['tokens_in'])
        self.assertEqual(view['usage']['origin'], 'unavailable')
        self.assertIsNone(view['evaluation'])
        self._assert_absent(HIDDEN_WHILE_RESERVED, view)

    def test_terminal_product_and_execution_verdicts_remain_distinct(self):
        trial = self._finished_trial()
        existing = self._existing_store()
        with patch('improvement_usage.trial_usage', side_effect=AssertionError('No live refresh')):
            view = views.read_trial(existing, self.owner, trial['trial_id'])
        stored = self.results_case.results.read(self.owner, trial['trial_id'], 1)
        self.assertEqual(view['status'], 'completed')
        self.assertEqual(view['verdict'], stored['verdict'])
        self.assertEqual(view['evaluation']['verdict'], stored['evaluation']['verdict'])
        self.assertEqual(
            view['execution_checks'],
            [{key: row[key] for key in ('id', 'verdict')} for row in stored['mandatory']],
        )
        self.assertEqual(view['usage']['origin'], 'stored_result')
        self.assertEqual(view['usage']['coverage']['status'], 'partial')
        self.assertIsNone(view['usage']['requests'])
        self._assert_absent(HIDDEN_WHEN_FINISHED, view)

    def test_foreign_and_non_owner_status_are_denied(self):
        trial = self.store_case.reserve()
        same_brain_agent = Principal('agent', 'agent', self.owner.brain_id)
        for principal in (self.store_case.other, same_brain_agent):
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                views.read_trial(self.assets, principal, trial['trial_id'])

    def test_corrupt_result_is_unavailable_instead_of_hidden_as_no_result(self):
        trial = self._finished_trial()
        with patch.object(self.assets.blobs, 'read', return_value=b'corrupted'):
            with self.assertRaises((IM.AssetUnavailable, ValueError)):
                views.read_trial(self.assets, self.owner, trial['trial_id'])

    def test_private_checker_details_are_dropped_and_known_usage_zero_is_preserved(self):
        trial, token, _ = self.results_case.staged(supported=True)
        real_evaluate = fixtures.EVAL.evaluate_trial

        def evaluate_with_private_notes(*args, **kwargs):
            evaluation = real_evaluate(*args, **kwargs)
            evaluation['criteria'][-1].update(
                reason=CONFIDENTIAL_NOTE, evidence={'expected': CONFIDENTIAL_NOTE}
            )
            return evaluation

        # Zero input tokens is a real measurement and must not be turned into "unknown".
        self.results_case.usage.update(
            tokens_in=0,
            tokens_out=19,
            requests=1,
            money={
                'currency': 'USD',
                'reported_usd': None,
                'estimated_usd': None,
                'subscription_equivalent_usd': 0.12,
            },
        )
        with patch.object(fixtures.EVAL, 'evaluate_trial', evaluate_with_private_notes):
            self.results_case.finish(trial, token)
        stored = self.results_case.results.read(self.owner, trial['trial_id'], 1)
        self.assertIn(CONFIDENTIAL_NOTE, json.dumps(stored))

        existing = self._existing_store()
        root = self.store_case.root
        before = _file_digests(root)
        view = views.read_trial(existing, self.owner, trial['trial_id'])
        after = _file_digests(root)
        # Reading is read-only: same files, same bytes, apart from SQLite's shared-memory file.
        self.assertEqual(set(before), set(after))
        self.assertEqual(_without_shm(before), _without_shm(after))

        self.assertNotIn(CONFIDENTIAL_NOTE, json.dumps(view))
        usage = view['usage']
        self.assertEqual(usage['tokens_in'], 0)
        self.assertEqual(usage['tokens_out'], 19)
        self.assertEqual(usage['requests'], 1)
        self.assertEqual(usage['money']['subscription_equivalent_usd'], 0.12)
        self.assertIsNone(usage['money']['reported_usd'])

    def test_broken_existing_result_pointer_is_not_reported_as_unknown_without_a_result(self):
        trial = self._finished_trial()
        self._rewrite_result_pointer('result_id', 'missing-result')
        with self.assertRaises(PermissionError):
            views.read_trial(self.assets, self.owner, trial['trial_id'])

    def test_captured_pointer_must_match_both_immutable_result_hash_and_blob_reference(self):
        trial = self._finished_trial()
        self._rewrite_result_pointer('blob_hash', 'f' * 64)
        with self.assertRaises(IM.AssetUnavailable):
            views.read_trial(self._existing_store(), self.owner, trial['trial_id'])


if __name__ == '__main__':
    unittest.main()
