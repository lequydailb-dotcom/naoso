"""The owner's read-only status page for one trial.

Everything shown comes from evidence that was already saved: opening the page must not pull fresh
usage numbers, must not expose private answers or the checker's notes, and must report a damaged
result as "unavailable" instead of pretending there is no result yet.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import unittest
from unittest.mock import patch

import improvement_store as IM
import test_improvement_trial_results as fixtures
from resonance_store import Principal

VIEWS_MODULE = 'improvement_trial_views'
views = importlib.import_module(VIEWS_MODULE) if importlib.util.find_spec(VIEWS_MODULE) else None

# Words that must never reach the serialised page at each stage of a trial.
SECRET_WORDS_WHEN_RESERVED = (
    'cli_path',
    'synthetic-unused-cli',
    'private-answer',
    'source_ref',
    'deadline_at',
)
SECRET_WORDS_WHEN_DONE = (
    'private-answer',
    'output_manifest',
    'live_guard',
    'capability_hash',
    'evidence',
)
CHECKER_SECRET = 'Private expected result and owner-only checker explanation'


def measured_usage():
    """Usage with a genuine zero, which the page has to keep as 0 and not blank out."""
    money = {
        'currency': 'USD',
        'reported_usd': None,
        'estimated_usd': None,
        'subscription_equivalent_usd': 0.12,
    }
    return {'tokens_in': 0, 'tokens_out': 19, 'requests': 1, 'money': money}


def fingerprint_tree(folder):
    """Map every file under `folder` to the sha256 of its bytes."""
    fingerprints = {}
    for entry in folder.rglob('*'):
        if entry.is_file():
            fingerprints[entry] = hashlib.sha256(entry.read_bytes()).hexdigest()
    return fingerprints


def ignoring_sqlite_shm(fingerprints):
    """SQLite may rewrite its shared-memory side file on a pure read, so leave it out."""
    return {
        entry: value for entry, value in fingerprints.items() if not entry.name.endswith('-shm')
    }


class TrialViewTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(views, 'Cold safe trial views are missing')
        results = fixtures.TrialResultTests()
        results.setUp()
        self.addCleanup(results.doCleanups)
        self.results_case = results
        self.store_case = results.f
        self.owner = results.f.owner
        self.assets = results.f.assets

    def _reopened(self):
        """A cold handle on the same database, as a separate read would get."""
        return IM.read_existing(self.assets.store.path, self.assets.blobs)

    def _page(self, trial, store=None, principal=None):
        source = self.assets if store is None else store
        reader = self.owner if principal is None else principal
        return views.read_trial(source, reader, trial['trial_id'])

    def _completed(self, **staging):
        trial, token, _ = self.results_case.staged(**staging)
        self.results_case.finish(trial, token)
        return trial

    def _saved_result(self, trial):
        return self.results_case.results.read(self.owner, trial['trial_id'], 1)

    def _check_hidden(self, page, words):
        text = json.dumps(page)
        for word in words:
            self.assertNotIn(word, text)

    def _edit_attempt_pointer(self, key, new_value):
        """Overwrite one field of the stored result pointer directly in SQLite."""
        with self.assets.store._conn() as connection:
            row = connection.execute('SELECT result_json FROM improvement_trial_attempts')
            pointer = json.loads(row.fetchone()[0])
            pointer[key] = new_value
            connection.execute(
                'UPDATE improvement_trial_attempts SET result_json=?', (json.dumps(pointer),)
            )

    # -- what the page shows ----------------------------------------------------------------

    def test_reserved_trial_shows_its_ledger_and_honestly_unknown_usage(self):
        trial = self.store_case.reserve()
        cold = self._reopened()
        no_usage = patch(
            'improvement_usage.trial_usage', side_effect=AssertionError('No usage refresh')
        )
        no_index = patch(
            'usage_index.improvement_events', side_effect=AssertionError('No index ingestion')
        )
        with no_usage, no_index:
            page = self._page(trial, cold)
        first_attempt = page['attempts'][0]
        self.assertEqual(page['status'], 'reserved')
        self.assertEqual(first_attempt['call_id'], trial['attempts'][0]['call_id'])
        self.assertIsNone(first_attempt['engine_at'])
        # No engine has run yet, so the numbers are unknown, which is different from zero.
        usage = page['usage']
        self.assertIsNone(usage['requests'])
        self.assertIsNone(usage['tokens_in'])
        self.assertEqual(usage['origin'], 'unavailable')
        self.assertIsNone(page['evaluation'])
        self._check_hidden(page, SECRET_WORDS_WHEN_RESERVED)

    def test_finished_trial_keeps_product_and_execution_verdicts_apart(self):
        trial = self._completed()
        cold = self._reopened()
        with patch('improvement_usage.trial_usage', side_effect=AssertionError('No live refresh')):
            page = self._page(trial, cold)
        saved = self._saved_result(trial)
        expected_checks = [
            {'id': row['id'], 'verdict': row['verdict']} for row in saved['mandatory']
        ]
        self.assertEqual(page['status'], 'completed')
        self.assertEqual(page['verdict'], saved['verdict'])
        self.assertEqual(page['evaluation']['verdict'], saved['evaluation']['verdict'])
        self.assertEqual(page['execution_checks'], expected_checks)
        usage = page['usage']
        self.assertEqual(usage['origin'], 'stored_result')
        self.assertEqual(usage['coverage']['status'], 'partial')
        self.assertIsNone(usage['requests'])
        self._check_hidden(page, SECRET_WORDS_WHEN_DONE)

    def test_checker_notes_are_stripped_and_a_measured_zero_survives(self):
        trial, token, _ = self.results_case.staged(supported=True)
        plain_evaluate = fixtures.EVAL.evaluate_trial

        def evaluate_and_annotate(*args, **kwargs):
            outcome = plain_evaluate(*args, **kwargs)
            outcome['criteria'][-1].update(
                reason=CHECKER_SECRET, evidence={'expected': CHECKER_SECRET}
            )
            return outcome

        self.results_case.usage.update(measured_usage())
        with patch.object(fixtures.EVAL, 'evaluate_trial', evaluate_and_annotate):
            self.results_case.finish(trial, token)
        # The secret really is in storage, so its absence from the page below means something.
        self.assertIn(CHECKER_SECRET, json.dumps(self._saved_result(trial)))

        cold = self._reopened()
        folder = self.store_case.root
        files_before = fingerprint_tree(folder)
        page = self._page(trial, cold)
        files_after = fingerprint_tree(folder)
        # Opening the page writes nothing: same file list and same bytes.
        self.assertEqual(set(files_before), set(files_after))
        self.assertEqual(ignoring_sqlite_shm(files_before), ignoring_sqlite_shm(files_after))

        self.assertNotIn(CHECKER_SECRET, json.dumps(page))
        usage = page['usage']
        self.assertEqual(usage['tokens_in'], 0)
        self.assertEqual(usage['tokens_out'], 19)
        self.assertEqual(usage['requests'], 1)
        self.assertEqual(usage['money']['subscription_equivalent_usd'], 0.12)
        self.assertIsNone(usage['money']['reported_usd'])

    # -- who may look, and damaged evidence -------------------------------------------------

    def test_other_brain_and_non_owner_agent_cannot_read_the_page(self):
        trial = self.store_case.reserve()
        agent_in_same_brain = Principal('agent', 'agent', self.owner.brain_id)
        for outsider in (self.store_case.other, agent_in_same_brain):
            with self.subTest(principal=outsider):
                with self.assertRaises(PermissionError):
                    self._page(trial, principal=outsider)

    def test_unreadable_blob_counts_as_unavailable_not_as_no_result(self):
        trial = self._completed()
        with patch.object(self.assets.blobs, 'read', return_value=b'corrupted'):
            with self.assertRaises((IM.AssetUnavailable, ValueError)):
                self._page(trial)

    def test_pointer_to_a_missing_result_is_refused(self):
        trial = self._completed()
        self._edit_attempt_pointer('result_id', 'missing-result')
        with self.assertRaises(PermissionError):
            self._page(trial)

    def test_pointer_with_a_wrong_blob_hash_is_unavailable(self):
        trial = self._completed()
        self._edit_attempt_pointer('blob_hash', 'f' * 64)
        with self.assertRaises(IM.AssetUnavailable):
            self._page(trial, self._reopened())


if __name__ == '__main__':
    unittest.main()
