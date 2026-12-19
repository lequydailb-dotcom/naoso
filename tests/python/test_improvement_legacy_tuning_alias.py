"""A legacy-B baseline may not get around a holdout alias that is declared later.

When a final-consumption holdout reuses the source snapshots of a tuning case, fresh
legacy reservations and admissions are refused, and they are refused before anything is
decrypted. A reservation that already existed before the declaration still replays.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

import test_improvement_experiment_lineage as lineage_fixture
from improvement_cases import CaseStore
from improvement_claude import ClaudeTrialAdapter
from improvement_experiment_admission import ExperimentAdmission
from improvement_experiment_lineage import current_fences
from improvement_trials import TrialStore

ALIAS_REFUSAL = 'improver_holdout_alias'
EARLIER_RESERVATION_KEY = 'legacy-before-holdout-declaration'
WATCHED_TABLES = ('improvement_trials', 'agent_calls', 'improvement_experiment_trial_links')
CASE_LOOKUP = 'SELECT case_json FROM improvement_cases WHERE case_set_id=? AND id=? AND brain_id=?'
ALIAS_CASE_SET_VERSION = 187


def renamed_holdout(snapshot_ids):
    """A qualification case built on the tuning case's own snapshots, under a new name."""
    return dict(
        id='renamed-legacy-holdout',
        family_key='renamed-legacy-source-family',
        split='qualification',
        task='Technical holdout alias.',
        snapshot_ids=snapshot_ids,
        answer={'value': 'technical independent check'},
        evaluator_refs=[],
    )


class LegacyTuningAliasTests(unittest.TestCase):
    def setUp(self):
        lineage = lineage_fixture.LineageTests()
        lineage.setUp()
        self.addCleanup(lineage.doCleanups)
        self.lineage = lineage
        self.assets = lineage.assets
        self.owner = lineage.owner
        self.trials = TrialStore(self.assets)
        self.request = deepcopy(lineage.request)

        # This reservation predates the alias, so it remains legitimate history.
        self.earlier_request = deepcopy(self.request)
        self.earlier = self.trials.reserve(
            self.owner, self.earlier_request, event_key=EARLIER_RESERVATION_KEY
        )
        self.proof = lineage.load()
        tuning = self.stored_case(self.request['case_set_id'], self.request['case_id'])
        alias_case = renamed_holdout(tuning['snapshot_ids'])
        CaseStore(self.assets).put_case_set(
            self.owner,
            [alias_case],
            ALIAS_CASE_SET_VERSION,
            event_key='declare-legacy-tuning-holdout',
        )

    def stored_case(self, case_set_id, case_id):
        lookup = (case_set_id, case_id, self.owner.brain_id)
        with closing(self.assets.store._conn()) as conn:
            case_json = conn.execute(CASE_LOOKUP, lookup).fetchone()[0]
        return json.loads(case_json)

    def table_sizes(self):
        sizes = []
        with closing(self.assets.store._conn()) as conn:
            for table in WATCHED_TABLES:
                sizes.append(conn.execute('SELECT count(*) FROM ' + table).fetchone()[0])
        return tuple(sizes)

    def no_decrypting(self, message):
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    def refused_as_alias(self):
        return self.assertRaisesRegex(PermissionError, ALIAS_REFUSAL)

    def test_new_reservation_is_refused_cold_while_the_old_one_replays(self):
        sizes_before = self.table_sizes()
        with self.no_decrypting('Legacy alias cannot decrypt'):
            with self.refused_as_alias():
                self.trials.reserve(
                    self.owner, self.request, event_key='deny-legacy-alias-new-reserve'
                )
            replay = self.trials.reserve(
                self.owner, self.earlier_request, event_key=EARLIER_RESERVATION_KEY
            )
            self.assertEqual(replay, self.earlier)
            stored = self.trials.get(self.owner, self.earlier['trial_id'])
            self.assertEqual(stored, self.earlier)
        self.assertEqual(self.table_sizes(), sizes_before)

    def test_admission_is_refused_before_preflight_or_decryption(self):
        sizes_before = self.table_sizes()
        preflight_guard = AssertionError('No native preflight for contaminated tuning')
        with (
            self.no_decrypting('Legacy admission cannot decrypt'),
            patch.object(ClaudeTrialAdapter, 'verify', side_effect=preflight_guard),
            self.refused_as_alias(),
        ):
            ExperimentAdmission(self.lineage.h.plans()).admit(
                self.owner,
                self.request['pins']['experiment_id'],
                self.lineage.comparison['id'],
                self.request['lineage']['cell_position'],
                expected_generation=self.lineage.frozen['generation'],
                event_key='deny-legacy-alias-owned-admission',
            )
        self.assertEqual(self.table_sizes(), sizes_before)

    def test_final_sql_fence_catches_the_later_alias_without_reading_sources(self):
        with closing(self.assets.store._conn()) as conn:
            with self.no_decrypting('SQL fence cannot decrypt'), self.refused_as_alias():
                current_fences(conn, self.owner.brain_id, self.proof)


if __name__ == '__main__':
    unittest.main()
