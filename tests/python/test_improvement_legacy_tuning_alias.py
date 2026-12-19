"""An old (legacy B) baseline cannot slip past a holdout alias declared afterwards.

Once a final-consumption holdout shares source snapshots with a tuning case, new legacy
reservations and admissions are refused, and the refusal comes before any decryption.
A reservation made before the declaration still replays from history.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import json
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_cases import CaseStore
from improvement_experiment_lineage import current_fences
from improvement_experiment_admission import ExperimentAdmission
from improvement_claude import ClaudeTrialAdapter
from improvement_trials import TrialStore
import test_improvement_experiment_lineage as lineage_fixture

ALIAS_REFUSAL = 'improver_holdout_alias'
HISTORY_EVENT_KEY = 'legacy-before-holdout-declaration'
COUNTED_TABLES = ('improvement_trials', 'agent_calls', 'improvement_experiment_trial_links')
CASE_JSON_SQL = (
    'SELECT case_json FROM improvement_cases WHERE case_set_id=? AND id=? AND brain_id=?'
)


def _holdout_alias(snapshot_ids):
    """A qualification case that reuses the tuning case's snapshots under another name."""
    return {
        'id': 'renamed-legacy-holdout',
        'family_key': 'renamed-legacy-source-family',
        'split': 'qualification',
        'task': 'Technical holdout alias.',
        'snapshot_ids': snapshot_ids,
        'answer': {'value': 'technical independent check'},
        'evaluator_refs': [],
    }


class LegacyTuningAliasTests(unittest.TestCase):
    def setUp(self):
        self.lineage = lineage_fixture.LineageTests()
        self.lineage.setUp()
        self.addCleanup(self.lineage.doCleanups)
        self.assets = self.lineage.assets
        self.owner = self.lineage.owner
        self.trials = TrialStore(self.assets)
        self.request = copy.deepcopy(self.lineage.request)

        # Reserved before the alias exists, so it stays valid history.
        self.history_request = copy.deepcopy(self.request)
        self.history = self.trials.reserve(
            self.owner, self.history_request, event_key=HISTORY_EVENT_KEY
        )
        self.proof = self.lineage.load()
        tuning_case = self.read_case(self.request['case_set_id'], self.request['case_id'])
        CaseStore(self.assets).put_case_set(
            self.owner,
            [_holdout_alias(tuning_case['snapshot_ids'])],
            187,
            event_key='declare-legacy-tuning-holdout',
        )

    def read_case(self, case_set_id, case_id):
        with closing(self.assets.store._conn()) as connection:
            raw = connection.execute(
                CASE_JSON_SQL, (case_set_id, case_id, self.owner.brain_id)
            ).fetchone()[0]
        return json.loads(raw)

    def counts(self):
        with closing(self.assets.store._conn()) as connection:
            return tuple(
                connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                for table in COUNTED_TABLES
            )

    def forbid_decryption(self, message):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    def test_lower_v2_reservation_rejects_alias_before_plaintext_but_replay_stays_cold(self):
        counts_before = self.counts()
        with self.forbid_decryption('Legacy alias cannot decrypt'):
            with self.assertRaisesRegex(PermissionError, ALIAS_REFUSAL):
                self.trials.reserve(
                    self.owner, self.request, event_key='deny-legacy-alias-new-reserve'
                )
            replayed = self.trials.reserve(
                self.owner, self.history_request, event_key=HISTORY_EVENT_KEY
            )
            self.assertEqual(replayed, self.history)
            self.assertEqual(self.trials.get(self.owner, self.history['trial_id']), self.history)
        self.assertEqual(self.counts(), counts_before)

    def test_owned_legacy_admission_rejects_before_native_preflight_or_plaintext(self):
        counts_before = self.counts()
        no_preflight = AssertionError('No native preflight for contaminated tuning')
        with (
            self.forbid_decryption('Legacy admission cannot decrypt'),
            patch.object(ClaudeTrialAdapter, 'verify', side_effect=no_preflight),
            self.assertRaisesRegex(PermissionError, ALIAS_REFUSAL),
        ):
            ExperimentAdmission(self.lineage.h.plans()).admit(
                self.owner,
                self.request['pins']['experiment_id'],
                self.lineage.comparison['id'],
                self.request['lineage']['cell_position'],
                expected_generation=self.lineage.frozen['generation'],
                event_key='deny-legacy-alias-owned-admission',
            )
        self.assertEqual(self.counts(), counts_before)

    def test_last_sql_fence_rejects_a_later_declaration_without_reading_sources(self):
        with closing(self.assets.store._conn()) as connection:
            with (
                self.forbid_decryption('SQL fence cannot decrypt'),
                self.assertRaisesRegex(PermissionError, ALIAS_REFUSAL),
            ):
                current_fences(connection, self.owner.brain_id, self.proof)


if __name__ == '__main__':
    unittest.main()
