"""Binding a real prepared operation to a qualification attempt, and the fences around it.

The candidate and release observers come from the qualification Session fixture.
The proposing operation is reserved through the records transaction itself, never
through a faked verifier or the normal native admission path. Input version 1 is
pinned so only the records are exercised: no SDK, CLI, account or provider runs.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import functools
import json
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import improvement_store as IM
from improvement_assets import capture_source
from improvement_cases import CaseStore
from improvement_comparison_plans import ExperimentPlans
from improvement_operation_execution import OperationExecution
from improvement_operation_records import OperationRecords
from improvement_operation_results import OperationResults
from improvement_qualification_records import read_attempt
from improvement_skill_candidates import SkillCandidates
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_host import HostContextStore
from improvement_trial_service import OwnerTrialService
import test_improvement_qualification_session as S
import test_improvement_trial_associations as A


_REAL_RUN, _REAL_POPEN = subprocess.run, subprocess.Popen

ACL_TOOLS = ('whoami', 'whoami.exe', 'icacls', 'icacls.exe')
CAPABILITY = 'c' * 64
PLAN_ID = 'association-experiment'
SKILL_TEXT = (
    b'---\nname: Owner report\ndescription: Summarize an authorized fixture.\n---\n'
    b'Retain owner rules.\n'
)
SOURCE_REF = 'brain-file:reports/source.txt'
SOURCE_METADATA = {
    'timezone': 'UTC',
    'data_period': 'engineering-period',
    'cutoff': '2026-10-22T00:00:00+00:00',
    'schema': 'text/plain',
    'freshness_policy': 'require_current_version',
}
ATTEMPT_EVENTS = "SELECT {} FROM improvement_events WHERE operation='native_qualification_attempt'"


def _acl_only(original, command, *args, **kwargs):
    if Path(command[0]).name.lower() not in ACL_TOOLS:
        raise AssertionError('No native, account or model process permitted by records fixture')
    return original(command, *args, **kwargs)


def _adopt_session(fixture, session):
    """Stand-in for HostSnapshotTests.setUp that builds its data inside the Session.

    The association fixture keeps its helper methods, but its owner, sources, blobs
    and database all become the Session's own, so nothing leaks outside it.
    """
    assets = session.assets
    fixture.root = session.root
    fixture.brain = Path(session.principal.brain_id)
    fixture.owner = session.principal
    fixture.database = assets.store
    fixture.assets = assets
    fixture.blobs = assets.blobs
    fixture.cases = CaseStore(assets)

    fixture.skill = fixture.brain / 'skills' / 'report' / 'SKILL.md'
    fixture.skill.parent.mkdir(parents=True)
    fixture.skill.write_bytes(SKILL_TEXT)
    source, raw = capture_source(
        fixture.brain, 'skill', 'report', pack_state_dir=fixture.root / 'packs'
    )
    fixture.target = assets.capture(
        fixture.owner, source, raw, event_key='qualification-operation-target'
    )

    fixture.protected = fixture.brain / 'owner.md'
    fixture.protected.write_bytes(b'Synthetic complete owner instructions.\n')
    fixture.raw = b'Private selected engineering fixture.\n'
    fixture.path = fixture.brain / 'reports' / 'source.txt'
    fixture.path.parent.mkdir()
    fixture.path.write_bytes(fixture.raw)
    fixture.ref = SOURCE_REF
    fixture.metadata = dict(SOURCE_METADATA)
    fixture.provider = BrainFileFixtures({fixture.ref: fixture.metadata})

    fixture.surface = {'kind': 'synthetic-owner-test', 'session_id': ''}
    fixture.engine = copy.deepcopy(session._pin)
    fixture.host = HostContextStore(
        assets,
        context_capture=fixture.context_capture,
        selected_engine=lambda: copy.deepcopy(fixture.engine),
        target_observer=fixture.targets,
        fixture_observer=fixture.provider,
    )


def _propose_request(definition, input_hash):
    return {
        'version': 1,
        'experiment_id': definition['experiment_id'],
        'context_id': definition['context_id'],
        'definition_hash': IM._hash(definition),
        'kind': 'propose',
        'role': 'improver',
        'purpose': 'improve_propose',
        'candidate_id': None,
        'parent_id': None,
        'input_hash': input_hash,
    }


class QualificationOperationBindingTests(unittest.TestCase):
    # Other suites reuse this setUp directly, so it relies on module helpers only.
    def setUp(self):
        session_suite = S.QualificationSessionTests()
        session_suite.setUp()
        self.addCleanup(session_suite.doCleanups)
        self.session = session = session_suite.open(maximum_queries=1)
        self.owner = session.principal
        self.assets = session.assets
        self.store = session.assets.store
        # Workspace ACL commands stay real; any other subprocess fails the test.
        # No verifier is invoked or patched anywhere in this fixture.
        for attribute, real in (('run', _REAL_RUN), ('Popen', _REAL_POPEN)):
            guard = functools.partial(_acl_only, real)
            self.enterContext(patch.object(subprocess, attribute, side_effect=guard))

        def adopt(fixture):
            _adopt_session(fixture, session)

        with patch.object(A.fixtures.HostSnapshotTests, 'setUp', adopt):
            self.association = A.AssociationTests()
            self.association.setUp()
        self.addCleanup(self.association.doCleanups)
        self.host = self.association.host
        case_set = self.association.create()
        baseline = self.assets.create_bundle(
            self.owner,
            [self.association.f.target['revision_id']],
            event_key='qualification-operation-baseline-bundle',
        )
        candidates = SkillCandidates(self.assets, pack_state_dir=session.root / 'packs')
        self.plans = ExperimentPlans(self.host, candidates)
        plan = {
            'experiment_id': PLAN_ID,
            'contract_id': self.association.saved['contract_id'],
            'case_set_id': case_set['case_set_id'],
            'base_bundle_id': baseline['bundle_id'],
            'expected_context_generation': 1,
            'repeat_policy': 'feasibility',
            'timeout_seconds': 300,
        }
        self.plans.create(self.owner, plan, event_key='qualification-operation-plan')
        self.trial_service = OwnerTrialService(self.host)
        self.execution = OperationExecution(self.plans, self.trial_service)
        self.records = OperationRecords(self.assets)
        self.data = {'task': 'Return an engineering role artifact', 'evidence': []}
        input_hash = self.assets.blobs.write(self.owner.brain_id, IM._json(self.data).encode())

        # Move the experiment into proposing by hand, then create and reserve the
        # operation inside the same transaction. This is fixture setup, not admission.
        with self.store._Tx(self.store) as tx:
            tx.execute(
                "UPDATE improvement_experiments SET phase='proposing',generation=generation+1"
            )
            stored = tx.execute('SELECT definition_json FROM improvement_experiments').fetchone()
            definition = json.loads(stored[0])
            operation = self.records._create_in(
                tx,
                self.owner,
                _propose_request(definition, input_hash),
                input_hash,
                expected_generation=2,
                event_key='qualification-operation-create',
            )
            reservation = self.records._reserve_attempt_in(
                tx,
                self.owner,
                operation['operation_id'],
                expected_generation=1,
                event_key='qualification-operation-fixture-reservation',
            )
        self.identifier = operation['operation_id']
        self.enterContext(patch('improvement_native_formats.input_version', return_value=1))

        claim = self.execution.claim(
            self.owner, self.identifier, expected_generation=reservation['generation']
        )
        self.token = claim['lease_token']
        leased = {'expected_generation': claim['generation'], 'lease_token': self.token}
        manifest = self.execution.materialize(self.owner, self.identifier, **leased)
        self.receipt = self.execution.workspace.prepare(self.identifier, 1, manifest)
        self.row = self.execution.prepared(
            self.owner, self.identifier, receipt=self.receipt, **leased
        )
        self.assertEqual(manifest['version'], 1)
        self.assertEqual(manifest['data'], self.data)
        self.assertEqual(self.execution.workspace.validate(self.receipt), manifest)

    def bind(self):
        return self.session.bind_attempt(
            self.execution,
            self.owner,
            self.identifier,
            expected_generation=self.row['generation'],
            lease_token=self.token,
            capability_hash=CAPABILITY,
        )

    def _ledger_call(self):
        return self.execution.ledger.get(self.row['attempts'][-1]['call_id'])

    def _scalar(self, sql):
        with closing(self.store._conn()) as db:
            return db.execute(sql).fetchone()[0]

    def _expected_binding(self, call_id):
        subject = 'improvement_operation:' + self.identifier
        return {
            'version': 1,
            'domain': 'qualification',
            'run_hash': self.session.run_hash,
            'brain_id': self.owner.brain_id,
            'kind': 'operation',
            'subject_id': self.identifier,
            'attempt': 1,
            'request_hash': self.row['request_hash'],
            'workspace_hash': IM._hash(self.receipt),
            'materialization_hash': self.receipt['input_hash'],
            'engine_config_hash': IM._hash(self.session._pin),
            'capability_hash': CAPABILITY,
            'call_id': call_id,
            'call_binding': {
                'brain_id': self.owner.brain_id,
                'purpose': 'improve_propose',
                'context_ref': 'improvement:' + PLAN_ID,
                'mirror_ref': subject,
                'reason_ref': subject + ':attempt:1',
                'attempt': 1,
            },
        }

    def test_actual_prepared_operation_binds_once_and_cold_authenticates_exact_call(self):
        binding = self.bind()
        self.assertEqual(self.bind(), binding)
        call_id = self.row['attempts'][-1]['call_id']
        call = self.execution.ledger.get(call_id)
        self.assertEqual((call['status'], call['engine_at']), ('reserved', None))
        self.assertEqual(binding, self._expected_binding(call_id))

        with closing(self.store._conn()) as db:
            events = list(db.execute(ATTEMPT_EVENTS.format('result_json')))
            self.assertEqual(len(events), 1, 'exact replay must consume no second budget/event')
            self.assertEqual(db.execute('SELECT count(*) FROM agent_calls').fetchone()[0], 1)
        blob_hash = json.loads(events[0][0])['blob_hash']
        on_disk = self.assets.blobs._path(self.owner.brain_id, blob_hash).read_text()
        self.assertTrue(on_disk.startswith('enc:'))
        self.assertNotIn(self.identifier, on_disk)
        self.assertTrue(self.execution.workspace.cleanup_proven(self.identifier, 1, self.receipt))

        # Once the Session is closed, the archive alone must authenticate the binding.
        self.session.close()
        archive, archived_owner = self.session.open_forensic(
            self.session.root, expected_run_hash=self.session.run_hash
        )
        from_archive = read_attempt(
            archive,
            archived_owner,
            kind='operation',
            subject_id=self.identifier,
            attempt=1,
            capability_hash=CAPABILITY,
        )
        self.assertEqual(from_archive, binding)
        with self.assertRaises(PermissionError):
            self.bind()

    def test_default_operation_products_refuse_actual_durable_run_before_and_after_binding(self):
        results = OperationResults(self.execution)

        def read_result():
            return results.read(self.owner, self.identifier, 1)

        def finish_result():
            return results.finish(
                self.owner,
                self.identifier,
                expected_generation=self.row['generation'],
                lease_token=self.token,
                capability_hash=CAPABILITY,
            )

        for stage in ('unlinked', 'linked'):
            if stage == 'linked':
                self.bind()
            for path, attempt in (('read', read_result), ('finish', finish_result)):
                with (
                    self.subTest(stage=stage, path=path),
                    self.assertRaisesRegex(PermissionError, 'non_product_execution_domain'),
                ):
                    attempt()
        self.assertEqual(self.execution.get(self.owner, self.identifier)['status'], 'prepared')
        call = self._ledger_call()
        self.assertEqual((call['status'], call['engine_at']), ('reserved', None))
        self.assertEqual(self._scalar('SELECT count(*) FROM improvement_operation_results'), 0)

    def test_actual_owner_source_drift_refuses_before_any_attempt_binding_event(self):
        self.association.f.protected.write_bytes(
            b'Changed complete owner instructions after preparation.\n'
        )
        with self.assertRaises(IM.ConflictError):
            self.bind()
        self.assertEqual(self._scalar(ATTEMPT_EVENTS.format('count(*)')), 0)
        call = self._ledger_call()
        self.assertEqual((call['status'], call['engine_at']), ('reserved', None))


if __name__ == '__main__':
    unittest.main()
