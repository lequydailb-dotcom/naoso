"""Baseline preparation is derived by the host and never creates a candidate or an arm.

Many suites build on ``PreparationTests`` as a fixture: they call ``setUp`` (optionally
with ``repeat_policy``), ``service``, ``freeze`` and ``admit``, and read ``f``,
``owner``, ``host``, ``store``, ``assets``, ``association``, ``plans`` and
``experiment``. Those names are part of the contract and stay.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import sqlite3
import subprocess
import threading
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import improvement_store as IM
from improvement_claude import ClaudeTrialAdapter
from improvement_comparison_plans import ExperimentPlans
from improvement_skill_candidates import SkillCandidates
from improvement_trials import TrialStore, _request
from improvement_preparation_protocol import preparation_schedule  # noqa: F401
import test_improvement_trial_associations as fixtures
from test_improvement_experiment_execution import _acl_only, _REAL_RUN, _REAL_POPEN

EXPERIMENT = 'association-experiment'
VERIFIED = {'supported': True, 'capability_hash': 'c' * 64}
REAL_SUBPROCESS = (('run', _REAL_RUN), ('Popen', _REAL_POPEN))


def _acl_guard(name, real):
    """Patch ``subprocess.<name>`` so only ACL helper commands reach the real call."""
    return patch.object(
        subprocess, name, side_effect=lambda *args, **kwargs: _acl_only(real, *args, **kwargs)
    )


def _count(connection, table, where=''):
    sql = 'SELECT count(*) FROM ' + table + (' WHERE ' + where if where else '')
    return connection.execute(sql).fetchone()[0]


class PreparationTests(unittest.TestCase):
    def setUp(self, repeat_policy='feasibility'):
        self.f = fixtures.AssociationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        for name, real in REAL_SUBPROCESS:
            guard = _acl_guard(name, real)
            guard.start()
            self.addCleanup(guard.stop)
        inner = self.f.f
        self.owner = self.f.owner
        self.host = self.f.host
        self.store = self.f.store
        self.assets = inner.assets
        self.association = self.f.create()
        base = self.assets.create_bundle(
            self.owner, [inner.target['revision_id']], event_key='preparation-base-bundle'
        )
        candidates = SkillCandidates(self.assets, pack_state_dir=inner.root / 'packs')
        self.plans = ExperimentPlans(self.host, candidates)
        definition = {
            'experiment_id': EXPERIMENT,
            'contract_id': self.f.saved['contract_id'],
            'case_set_id': self.association['case_set_id'],
            'base_bundle_id': base['bundle_id'],
            'expected_context_generation': 1,
            'repeat_policy': repeat_policy,
            'timeout_seconds': 120,
        }
        self.experiment = self.plans.create(
            self.owner, definition, event_key='owner-create-preparation-experiment'
        )

    def service(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_preparation'),
            'Real host preparation admission is absent',
        )
        from improvement_preparation import PreparationService

        return PreparationService(self.plans)

    def freeze(self):
        return self.service().freeze(
            self.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='owner-freeze-baseline-preparation',
        )

    def admit(self, **changes):
        event_key = changes.pop('event_key', 'owner-next-baseline-preparation')
        with (
            patch.object(ClaudeTrialAdapter, 'verify', return_value=VERIFIED),
            _acl_guard('run', _REAL_RUN),
            _acl_guard('Popen', _REAL_POPEN),
        ):
            return self.service().admit_next(
                self.owner, EXPERIMENT, expected_generation=2, event_key=event_key, **changes
            )

    def _next(self, service, event_key):
        return service.admit_next(
            self.owner, EXPERIMENT, expected_generation=2, event_key=event_key
        )

    def _phase(self):
        return self.plans.records.get(self.owner, EXPERIMENT)['phase']

    def test_existing_experiment_without_candidate_can_freeze_and_admit_actual_baseline(self):
        frozen = self.freeze()
        self.assertEqual(frozen['cell_count'], 1)
        request = self.admit().request
        head = (request['version'], request['variant'], request['case_id'])
        self.assertEqual(head, (3, 'baseline', 'case-0'))
        self.assertEqual(_request(request), request)
        self.assertNotIn('candidate_bundle_hash', request['pins'])
        self.assertNotIn('lineage', request)
        self.assertEqual(request['preparation']['preparation_id'], frozen['preparation_id'])
        expected_rows = (
            ('improvement_skill_candidates', 0),
            ('improvement_experiment_arms', 0),
            ('improvement_comparisons', 0),
            ('improvement_trials', 1),
            ('improvement_preparation_trial_links', 1),
        )
        with closing(self.store._conn()) as connection:
            for table, rows in expected_rows:
                self.assertEqual(_count(connection, table), rows)
            call = connection.execute('SELECT * FROM agent_calls').fetchone()
            self.assertEqual(
                (call['purpose'], call['status'], call['brain_id']),
                ('improve_probe', 'reserved', self.owner.brain_id),
            )

    def test_next_replay_after_stop_does_not_probe_decrypt_or_mint_new_deadline(self):
        self.freeze()
        first = self.admit()
        self.plans.records.begin_stop(
            self.owner,
            EXPERIMENT,
            kind='cancelled',
            reason='owner_requested',
            expected_generation=2,
            event_key='stop-preparation-replay',
        )
        no_decrypt = AssertionError('Replay cannot decrypt')
        no_probe = AssertionError('Replay cannot probe')
        with (
            patch.object(self.assets.blobs, 'read', side_effect=no_decrypt),
            patch.object(ClaudeTrialAdapter, 'verify', side_effect=no_probe),
        ):
            replay = self._next(self.service(), 'owner-next-baseline-preparation')
        self.assertEqual(replay, first)

    def test_case_and_schedule_substitution_cannot_reserve_or_use_legacy_downgrade(self):
        self.freeze()
        admitted = self.admit()
        trials = TrialStore(self.assets)
        forged = (('case_id', 'case-2'), ('repeat', 2))
        for key, value in forged:
            with (
                self.subTest(key=key),
                self.assertRaises((ValueError, PermissionError, IM.ConflictError)),
            ):
                trials.reserve(
                    self.owner,
                    {**admitted.request, key: value},
                    event_key='forged-preparation-' + key,
                )
        with self.assertRaises((ValueError, PermissionError)):
            trials.reserve(
                self.owner,
                {**admitted.request, 'version': 1},
                event_key='legacy-preparation-downgrade',
            )
        with closing(self.store._conn()) as connection:
            self.assertEqual(_count(connection, 'agent_calls'), 1)
            self.assertEqual(_count(connection, 'improvement_qualification_claims'), 0)

    def test_native_unavailable_or_late_source_drift_creates_no_call_or_link(self):
        self.freeze()
        service = self.service()
        unavailable = {'supported': False}
        with (
            patch.object(ClaudeTrialAdapter, 'verify', return_value=unavailable),
            self.assertRaises(ValueError),
        ):
            self._next(service, 'unavailable-preparation-native')

        def verify_while_source_changes(adapter):
            changed = b'Changed protected instructions during synthetic preflight.\n'
            self.f.f.protected.write_bytes(changed)
            return dict(VERIFIED)

        with (
            patch.object(ClaudeTrialAdapter, 'verify', verify_while_source_changes),
            self.assertRaises(IM.ConflictError),
        ):
            self._next(service, 'drifting-preparation-source')
        with closing(self.store._conn()) as connection:
            self.assertEqual(_count(connection, 'agent_calls'), 0)
            self.assertEqual(_count(connection, 'improvement_preparation_trial_links'), 0)

    def test_concurrent_next_admissions_cannot_allocate_the_same_baseline_cell(self):
        self.freeze()
        start_together = threading.Barrier(2)
        service = self.service()

        def race(index):
            start_together.wait(timeout=10)
            try:
                return self._next(service, 'concurrent-preparation-next-' + str(index))
            except IM.ConflictError:
                return None

        with (
            patch.object(ClaudeTrialAdapter, 'verify', return_value=VERIFIED),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            outcomes = list(pool.map(race, (1, 2)))
        winners = [item for item in outcomes if item is not None]
        self.assertEqual(len(winners), 1)
        with closing(self.store._conn()) as connection:
            self.assertEqual(_count(connection, 'improvement_trials'), 1)
            self.assertEqual(_count(connection, 'agent_calls'), 1)

    def test_final_sql_fence_rejects_holdout_alias_added_after_slow_lineage_read(self):
        from improvement_preparation_lineage import (
            load_preparation_lineage,
            current_preparation_fences,
        )

        self.freeze()
        admitted = self.admit()
        case_set = self.association['case_set_id']
        brain = self.owner.brain_id
        with self.store._Tx(self.store) as connection:
            proof = load_preparation_lineage(
                connection,
                brain,
                admitted.request,
                blobs=self.assets.blobs,
                current=True,
                require_link=True,
                trial_id=admitted.trial_id,
            )
            fingerprint = connection.execute(
                'SELECT fingerprint FROM improvement_case_families '
                "WHERE case_set_id=? AND case_id='case-0' ORDER BY fingerprint",
                (case_set,),
            ).fetchone()[0]
            # Insert a sibling holdout case right where the slow read ends. It is synthetic
            # storage only: no private answer and no model input are involved.
            connection.execute(
                'INSERT INTO improvement_case_families VALUES(?,?,?,?,?)',
                (case_set, 'case-1', brain, fingerprint, 'qualification'),
            )
            with self.assertRaisesRegex(PermissionError, 'preparation_holdout_alias'):
                current_preparation_fences(connection, brain, proof)

    def _manual_candidate(self):
        """Declare an edit region and stage a hand-written candidate on it."""
        raw = self.f.f.skill.read_bytes()
        start, end = raw.index(b'Retain owner rules.'), len(raw)
        target = self.f.f.target
        authoring = self.plans.authoring
        authority = authoring.declare_region(
            self.owner,
            EXPERIMENT,
            target['revision_id'],
            start,
            end,
            expected_target_generation=1,
            event_key='preparation-manual-edit-region',
        )
        edit = {
            'version': 1,
            'target_id': target['target_id'],
            'base_revision_id': target['revision_id'],
            'before_hash': target['source_hash'],
            'operation': 'replace_body_region',
            'start': start,
            'end': end,
            'replacement': 'Retain owner rules.\nCheck every subtotal.\n',
            'hypothesis': 'Count authorized rows.',
            'failure_signature': 'Omitted row.',
            'expected_behavior': 'Each row counted once.',
            'possible_regressions': ['Duplicate row.'],
            'evidence_refs': [],
            'angle': 'execution',
        }
        candidate = authoring.stage(
            self.owner, EXPERIMENT, edit, event_key='preparation-manual-candidate'
        )
        return candidate['candidate_id'], authority['authority_id']

    def test_binding_manual_arm_cannot_strand_incomplete_preparation(self):
        self.freeze()
        candidate_id, authority_id = self._manual_candidate()
        arm_row = (
            EXPERIMENT,
            self.owner.brain_id,
            candidate_id,
            authority_id,
            'f' * 64,
            '{}',
            time.time(),
        )
        with self.store._Tx(self.store) as connection:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'preparation_incomplete'):
                connection.execute(
                    'INSERT INTO improvement_experiment_arms VALUES(?,?,1,?,?,1,?,?,?)', arm_row
                )
        with self.assertRaisesRegex(IM.ConflictError, 'preparation_incomplete'):
            self.plans.bind_arm(
                self.owner,
                EXPERIMENT,
                candidate_id,
                authority_id,
                expected_generation=2,
                event_key='bind-arm-before-preparation-complete',
            )
        self.assertEqual(self._phase(), 'preparing')

    def test_unfinished_baseline_cannot_be_sealed_as_proposer_input(self):
        self.freeze()
        self.admit()
        with self.assertRaisesRegex(IM.ConflictError, 'preparation_results_incomplete'):
            self.service().complete(
                self.owner,
                EXPERIMENT,
                expected_generation=2,
                event_key='complete-unfinished-preparation',
            )
        self.assertEqual(self._phase(), 'preparing')
        with closing(self.store._conn()) as connection:
            sealed = _count(connection, 'improvement_events', "operation='preparation_complete'")
            self.assertEqual(sealed, 0)


if __name__ == '__main__':
    unittest.main()
