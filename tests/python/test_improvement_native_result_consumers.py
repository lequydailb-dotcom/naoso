"""Result publication over the real encrypted SQLite store, fed with made-up native traces.

``NativeOperationResultTests`` doubles as a producer fixture for the downstream tests:
they call ``setUp``, ``prepare_trace`` and ``finish`` and then read ``execution``,
``results``, ``owner``, ``identifier`` and ``content``, so those names are kept.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
from improvement_operation_evidence import OperationEvidence
from improvement_operation_profile import OperationProfile
from improvement_operation_results import OperationResults
import test_improvement_operation_execution as O
import test_improvement_operation_profile2 as B
import test_improvement_native_trace_checks as N

CAPABILITY = 'c' * 64
TRIAL_CAPABILITY = 'd' * 64


def _no_stderr(_line):
    return None


def _sdk_options(cwd):
    return SimpleNamespace(cwd=cwd, session_id=None, _on_stderr=_no_stderr)


def _cold_history_guard():
    return AssertionError('cold history cannot warm sources')


def _observe_run(profile, session, tools, model, content):
    """Feed init, one assistant turn and a successful result; return the events."""
    from claude_agent_sdk import SystemMessage, AssistantMessage, ResultMessage

    events = profile.observe(SystemMessage('init', {'session_id': session, 'tools': tools}))
    events += profile.observe(AssistantMessage([], model=model, session_id=session))
    events += profile.observe(ResultMessage('success', 1, 1, False, 1, session, result=content))
    return events


def _verdicts(rows):
    return {row['id']: row for row in rows}


class NativeOperationResultTests(unittest.TestCase):
    def setUp(self):
        fixture = O.OperationExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        execution = fixture.execution()
        self.execution = execution
        real_materialize = execution.materialize

        def materialize_v2(*args, **kwargs):
            return {**real_materialize(*args, **kwargs), 'version': 2}

        # Test-only bump to input version 2; product code never upgrades the emitter.
        self.enterContext(patch.object(execution, 'materialize', side_effect=materialize_v2))
        self.row, self.token, self.workspace = fixture.prepared(execution)
        self.owner = fixture.owner
        self.identifier = self.row['operation_id']
        self.pin = execution.guard(self.owner, self.identifier)[1]['engine_config']
        self.manifest = execution.workspace.validate(self.workspace)
        self.evidence = OperationEvidence(execution)
        self.results = OperationResults(execution)

        async def start_engine_first():
            self.row = execution.start_engine(
                self.owner,
                self.identifier,
                expected_generation=self.row['generation'],
                lease_token=self.token,
            )

        self.profile = OperationProfile(
            self.pin,
            execution.workspace,
            self.workspace,
            CAPABILITY,
            before_query=start_engine_first,
        )
        binding = 'improvement_native_profile.NativeProfileBinding'
        with patch(binding, B.EngineeringOperationBinding):
            self.profile.bind_native_runtime(
                object(), environment={'engineering': 'binding seam only'}
            )
        self.profile.options(_sdk_options(self.workspace['path']))
        asyncio.run(self.profile.before_query())

    def _lease_check(self, connection):
        self.execution._leased(
            connection, self.owner, self.identifier, self.row['generation'], self.token, time.time()
        )

    def prepare_trace(self, *, denied=False, persist=True):
        profile, input_hash = self.profile, self.manifest['request']['input_hash']
        draft = N.trace('operation', self.workspace, self.pin, system_prompt=profile.system_prompt)
        profile._native_binding.delivery = N.delivery(
            'operation', self.workspace, draft, profile.user_prompt(), input_hash
        )
        self.content = '{"value":"日本語\\r\\n"}\r\n'
        events = _observe_run(profile, 'session-a', N.TOOLS[:1], self.pin['model'], self.content)
        self.packets = N.trace('operation', self.workspace, self.pin, events, profile.system_prompt)
        ready = next(p['body'] for p in self.packets if p['body']['type'] == 'worker_ready')
        ready['capability_hash'] = CAPABILITY
        self.scope = attempt_scope(
            kind='operation',
            brain_id=self.owner.brain_id,
            receipt=self.workspace,
            config_pin=self.pin,
            capability_hash=CAPABILITY,
        )
        from improvement_native_trace_checks import validate_native_trace

        self.validated = validate_native_trace(
            self.packets,
            kind='operation',
            receipt=self.workspace,
            pin=self.pin,
            capability_hash=CAPABILITY,
            system_prompt=profile.system_prompt,
            user_prompt=profile.user_prompt(),
            data_hash=input_hash,
        )
        if persist:
            store = NativeImageDecisionStore(self.execution.assets)

            def decide(connection, joined):
                self._lease_check(connection)
                return 'deny' if denied and joined['purpose'] == 'query' else 'allow'

            for joined in self.validated['joins']:
                store.persist(self.owner, joined, scope_hash=self.scope, current=decide)
        for packet in self.packets:
            self.evidence.append(
                self.owner,
                self.identifier,
                packet,
                expected_generation=self.row['generation'],
                lease_token=self.token,
            )

    def finish(self):
        return self.results.finish(
            self.owner,
            self.identifier,
            expected_generation=self.row['generation'],
            lease_token=self.token,
            capability_hash=CAPABILITY,
        )

    def test_actual_operation_result_consumes_drained_history_and_four_cold_durable_allows(self):
        self.prepare_trace()
        finished = self.finish()
        report = self.results.read(self.owner, self.identifier, 1)
        self.assertEqual(finished['status'], 'completed')
        self.assertEqual(report['version'], 2)
        artifact = self.results.artifact(self.owner, self.identifier, 1)
        self.assertEqual(artifact.decode(), self.content)
        checks = _verdicts(report['checks'])
        for key in ('completion', 'installation', 'native_authorization', 'native_input_delivery'):
            self.assertEqual(checks[key]['verdict'], 'pass', checks)
        for key in ('actual_reasoning', 'native_qualification'):
            self.assertEqual(checks[key]['verdict'], 'unknown')

    def test_missing_actual_durable_decision_refuses_publication_without_settling_call(self):
        self.prepare_trace(persist=False)
        with self.assertRaises(PermissionError):
            self.finish()
        call = self.execution.ledger.get(self.row['attempts'][-1]['call_id'])
        self.assertEqual(call['status'], 'running')

    def test_denied_actual_durable_query_refuses_successful_publication(self):
        self.prepare_trace(denied=True)
        with self.assertRaises(PermissionError):
            self.finish()

    def test_final_transaction_rereads_actual_encrypted_decisions(self):
        self.prepare_trace()
        real_write = self.execution.blobs.write
        flipped = []

        def flip_query_decision(connection):
            last = self.validated['joins'][-1]
            key = 'native-image:' + IM._hash([self.scope, last['launch_nonce'], 'query'])
            # Deliberate SQL tampering, done outside the immutable owner on purpose.
            connection.execute('DROP TRIGGER improvement_events_update')
            stored = connection.execute(
                'SELECT result_json FROM improvement_events WHERE event_key=?', (key,)
            ).fetchone()
            decision = json.loads(stored[0])
            decision['decision'] = 'deny'
            connection.execute(
                'UPDATE improvement_events SET result_json=? WHERE event_key=?',
                (IM._json(decision), key),
            )

        def write_then_revoke(brain, raw):
            written = real_write(brain, raw)
            if b'"trace_hashes"' in raw and not flipped:
                flipped.append(True)
                with self.execution.store._Tx(self.execution.store) as connection:
                    flip_query_decision(connection)
            return written

        with (
            patch.object(self.execution.blobs, 'write', side_effect=write_then_revoke),
            self.assertRaises((PermissionError, AssetUnavailable, IM.ConflictError)),
        ):
            self.finish()
        self.assertTrue(flipped, 'control must reach the post-check publication boundary')

    def test_historical_read_is_cold_after_cleanup_but_still_authenticates_encrypted_history(self):
        self.prepare_trace()
        self.finish()
        execution = self.execution
        execution.workspace.cleanup_proven(self.identifier, 1, self.workspace)
        with patch.object(execution.host, '_snapshot_observe', side_effect=_cold_history_guard()):
            report = self.results.read(self.owner, self.identifier, 1)
        self.assertEqual(report['version'], 2)
        with closing(execution.store._conn()) as connection:
            first = connection.execute(
                'SELECT blob_hashes_json FROM improvement_operation_observations WHERE operation_id=? ORDER BY sequence LIMIT 1',
                (self.identifier,),
            ).fetchone()
        execution.blobs._path(self.owner.brain_id, json.loads(first[0])[0]).unlink()
        with self.assertRaises(AssetUnavailable):
            self.results.read(self.owner, self.identifier, 1)


class LegacyProductStreamingTests(unittest.TestCase):
    def test_legacy_product_refusal_precedes_decrypting_later_events(self):
        import test_improvement_trials as T
        from improvement_trial_evidence import TrialEvidence
        from improvement_trial_products import TrialProducts

        fixture = T.TrialStoreTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        row = fixture.product_trace()[0]
        real_decode = TrialEvidence._decode

        def decode_up_to_three(reader, brain, record):
            # Packet 3 is corrupted; anything past it being decrypted means the legacy
            # owner read ahead instead of refusing at the first bad hash.
            sequence = record['sequence']
            if sequence > 3:
                raise AssertionError('legacy owner buffered future decrypted packets')
            packet = real_decode(reader, brain, record)
            if sequence == 3:
                packet['event']['hash'] = '0' * 64
            return packet

        with (
            patch.object(TrialEvidence, '_decode', decode_up_to_three),
            closing(fixture.rs._conn()) as connection,
        ):
            stored = fixture.trials._row(connection, fixture.owner.brain_id, row['trial_id'])
            with self.assertRaisesRegex(IM.ConflictError, 'trial_artifact_hash_mismatch'):
                TrialProducts(fixture.trials)._products(connection, stored)


import test_improvement_view_sources as V
import test_improvement_view_next as VN


class NativeTrialResultTests(V.SourceFixture, unittest.IsolatedAsyncioTestCase):
    owned_service, admit = VN.ViewNextTests.owned_service, VN.ViewNextTests.admit

    def _prepare_workspace(self, trials, admitted):
        """Claim, materialize at version 4 and prepare; return (row, token, manifest, workspace)."""
        row = trials.claim(self.owner, admitted.trial_id, expected_generation=1)
        token = row['lease_token']
        real_materialization = trials._materialization

        def materialization_v4(*args, **kwargs):
            return {**real_materialization(*args, **kwargs), 'version': 4}

        self.enterContext(patch.object(trials, '_materialization', side_effect=materialization_v4))
        manifest = trials.materialize(
            self.owner,
            admitted.trial_id,
            expected_generation=row['generation'],
            lease_token=token,
            baseline_context=self.host.context_loader(self.owner, admitted.request),
        )
        workspace = trials.workspace.prepare(admitted.trial_id, 1, manifest)
        row = trials.prepared(
            self.owner,
            admitted.trial_id,
            expected_generation=row['generation'],
            lease_token=token,
            receipt=workspace,
        )
        return row, token, manifest, workspace

    async def test_actual_trial4_products_finish_and_cold_read_authenticate_durable_native_history(
        self,
    ):
        from improvement_claude import ClaudeTrialAdapter, TrialProfile
        from improvement_sandbox import FixtureBroker, trial_system_prompt
        from improvement_trial_evidence import TrialEvidence
        from improvement_trial_results import TrialResults
        from improvement_native_trace_checks import validate_native_trace
        from test_improvement_trial_profile4 import EngineeringBinding

        service, _ = self.owned_service()
        trials = service.trials
        supported = {'supported': True, 'capability_hash': TRIAL_CAPABILITY}
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=supported):
            admitted = self.admit(service)
        trial_id = admitted.trial_id
        row, token, manifest, workspace = self._prepare_workspace(trials, admitted)
        configuration = admitted.request['engine_config']
        fixtures = manifest['case']['fixtures']
        selected = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
        profile = TrialProfile(
            {key: configuration[key] for key in selected},
            FixtureBroker(fixtures, manifest['grant_hash']),
            trial_system_prompt(manifest),
        )
        profile.bind_installation(manifest, workspace, TRIAL_CAPABILITY)
        prompt = IM._json(
            {
                'task': manifest['case']['task'],
                'fixtures': [
                    {key: item[key] for key in ('snapshot_id', 'source')} for item in fixtures
                ],
            }
        )
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringBinding):
            profile.bind_native_runtime(object(), environment={}, user_prompt=prompt)
        profile.options(_sdk_options(workspace['path']))
        draft = N.trace(
            workspace=workspace, configuration=configuration, system_prompt=profile.system_prompt
        )
        profile._native_binding.delivery = N.delivery(
            'trial', workspace, draft, prompt, workspace['input_hash']
        )
        content = '{"value":"trial Unicode 日本語"}\r\n'
        events = _observe_run(profile, 'trial-session', N.TOOLS, configuration['model'], content)
        packets = N.trace(
            workspace=workspace,
            configuration=configuration,
            events=events,
            system_prompt=profile.system_prompt,
        )
        native = validate_native_trace(
            packets,
            kind='trial',
            receipt=workspace,
            pin=configuration,
            capability_hash=TRIAL_CAPABILITY,
            system_prompt=profile.system_prompt,
            user_prompt=prompt,
            data_hash=workspace['input_hash'],
        )
        decisions = NativeImageDecisionStore(self.assets)
        scope = attempt_scope(
            kind='trial',
            brain_id=self.owner.brain_id,
            receipt=workspace,
            config_pin=configuration,
            capability_hash=TRIAL_CAPABILITY,
        )
        row = trials.start_engine(
            self.owner, trial_id, expected_generation=row['generation'], lease_token=token
        )
        evidence = TrialEvidence(trials)
        for packet in packets:
            evidence.append(
                self.owner,
                trial_id,
                packet,
                expected_generation=row['generation'],
                lease_token=token,
            )
        # Evaluation cannot be staged until every native image join has a durable decision.
        with self.assertRaises(PermissionError):
            trials.stage_evaluation(
                self.owner, trial_id, expected_generation=row['generation'], lease_token=token
            )
        for joined in native['joins']:
            decisions.persist(
                self.owner, joined, scope_hash=scope, current=lambda connection, value: 'allow'
            )
        row = trials.stage_evaluation(
            self.owner, trial_id, expected_generation=row['generation'], lease_token=token
        )
        results = TrialResults(trials)

        def live_guard():
            return self.host.live_guard(self.owner, admitted.request)

        result = results.finish(
            self.owner,
            trial_id,
            expected_generation=row['generation'],
            lease_token=token,
            capability_hash=TRIAL_CAPABILITY,
            live_guard=live_guard,
            checker_registry={},
        )
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(trials.read_artifact(self.owner, trial_id, 1).decode(), content)
        with patch.object(self.host, '_snapshot_observe', side_effect=_cold_history_guard()):
            report = results.read(self.owner, trial_id, 1)
        checks = _verdicts(report['mandatory'])
        for key in ('completion', 'native_authorization'):
            self.assertEqual(checks[key]['verdict'], 'pass')
        for key in ('actual_reasoning', 'native_qualification'):
            self.assertEqual(checks[key]['verdict'], 'unknown')
        with closing(self.assets.store._conn()) as connection:
            latest = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_image_decision' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        blob = json.loads(latest[0])['blob_hashes'][0]
        self.assets.blobs._path(self.owner.brain_id, blob).unlink()
        with self.assertRaises(AssetUnavailable):
            results.read(self.owner, trial_id, 1)


if __name__ == '__main__':
    unittest.main()
