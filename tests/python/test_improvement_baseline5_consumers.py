"""Native baseline5 consumers fed synthetic captures; nothing native or provider-side runs."""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import improvement_store as IM
import improvement_trial_checks as checks
from improvement_blobs import AssetUnavailable
from improvement_claude import TrialProfile
from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
from improvement_native_trace_checks import validate_native_trace
from improvement_sandbox import FixtureBroker, _effective_hash, trial_system_prompt
from improvement_trial_evidence import TrialEvidence
from improvement_trial_results import TrialResults
import test_improvement_native_runner_evidence as runner_evidence
import test_improvement_native_trace_checks as trace_fixture
import test_improvement_trial_checks as checks_fixture
import test_improvement_trial_profile4 as profile4
import test_improvement_trials as trials_fixture

BASELINE_POLICY = 'baseline_inline'
CAPABILITY = 'c' * 64
SDK_MCP_CONFIG = {'mcpServers': {'fixture': {'type': 'sdk', 'name': 'fixture'}}}
PIN_FIELDS = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')


def baseline_trace(workspace, pin, system_prompt, events=None):
    packets = trace_fixture.trace('trial', workspace, pin, events, system_prompt)
    query = next(
        packet['body']
        for packet in packets
        if packet['body']['type'] == 'dispatch_observed' and packet['body']['purpose'] == 'query'
    )
    inline_tools = trace_fixture.TOOLS[:1]
    policy = dict(trace_fixture.query_policy('trial', pin, workspace, system_prompt))
    policy['tool_policy'] = BASELINE_POLICY
    policy['tools'] = inline_tools
    query['dispatch']['argument_consistency'].update(
        tool_policy=BASELINE_POLICY,
        tools=inline_tools,
        expected_hash=IM._hash(policy),
        mcp_config_hash=IM._hash(SDK_MCP_CONFIG),
    )
    query['dispatch_hash'] = IM._hash(query['dispatch'])
    return packets


def set_worker_capability(packets, capability):
    ready = next(packet['body'] for packet in packets if packet['body']['type'] == 'worker_ready')
    ready['capability_hash'] = capability


def user_prompt_for(manifest):
    case = manifest['case']
    sources = [
        {'snapshot_id': item['snapshot_id'], 'source': item['source']} for item in case['fixtures']
    ]
    return IM._json({'task': case['task'], 'fixtures': sources})


def allow_everything(_):
    return {'decision': 'allow', 'durable_evidence_hash': 'a' * 64}


class BaselineRecordChecksTests(unittest.TestCase):
    def setUp(self):
        fixture = checks_fixture.TrialChecksTests()
        fixture.setUp()
        self.fixture = fixture
        fixture.manifest['version'] = 5
        fixture.workspace.update(
            input_hash=IM._hash(fixture.manifest), effective_hash=_effective_hash(fixture.manifest)
        )
        fixture.receipt.update(
            version=5,
            input_hash=fixture.workspace['input_hash'],
            effective_hash=fixture.workspace['effective_hash'],
        )
        packets = baseline_trace(
            fixture.workspace,
            fixture.request['engine_config'],
            trial_system_prompt(fixture.manifest),
        )
        fixture.receipt['native_input_delivery'] = trace_fixture.delivery(
            'trial',
            fixture.workspace,
            packets,
            user_prompt_for(fixture.manifest),
            fixture.workspace['input_hash'],
        )
        self.rebuild()

    def rebuild(self):
        fixture = self.fixture
        refreshed = []
        for event in fixture.events:
            if event['type'] == 'installation_receipt':
                event = {**event, 'receipt': fixture.receipt, 'hash': IM._hash(fixture.receipt)}
            refreshed.append(event)
        fixture.events = refreshed
        self.packets = baseline_trace(
            fixture.workspace,
            fixture.request['engine_config'],
            trial_system_prompt(fixture.manifest),
            fixture.events,
        )
        set_worker_capability(self.packets, fixture.capability)

    def check(self, reader=allow_everything):
        fixture = self.fixture
        invariants = checks.execution_invariants(
            fixture.request,
            fixture.manifest,
            fixture.workspace,
            self.packets,
            fixture.capability,
            contract=fixture.contract,
            read_decision=reader,
        )
        return {row['id']: row for row in invariants}

    def test_baseline5_records_require_exact_receipt_and_delivery_without_claiming_read_or_reasoning(
        self,
    ):
        rows = self.check()
        passing = (
            'materialization',
            'workspace_binding',
            'installation',
            'tool_inventory',
            'native_trace',
            'native_authorization',
            'native_input_delivery',
            'completion',
        )
        for name in passing:
            self.assertEqual(rows[name]['verdict'], 'pass', rows)
        for name in ('asset_observed_use', 'actual_reasoning', 'native_qualification'):
            self.assertEqual(rows[name]['verdict'], 'unknown')
        delivery_evidence = rows['native_input_delivery']['evidence']
        self.assertEqual(delivery_evidence['provider_acceptance'], 'unknown')

    def test_baseline_policy_requires_explicit_trial_selection_and_refuses_operation_or_pinned_default(
        self,
    ):
        fixture = self.fixture
        system_prompt = trial_system_prompt(fixture.manifest)
        trace_args = {
            'kind': 'trial',
            'receipt': fixture.workspace,
            'pin': fixture.request['engine_config'],
            'capability_hash': fixture.capability,
            'system_prompt': system_prompt,
            'user_prompt': 'unused',
            'data_hash': fixture.workspace['input_hash'],
        }
        with self.assertRaises(ValueError):
            validate_native_trace(self.packets, **trace_args)
        # Leaving out the installation event keeps a different delivery error from masking the
        # policy validation.
        bare = baseline_trace(fixture.workspace, fixture.request['engine_config'], system_prompt)
        set_worker_capability(bare, fixture.capability)
        validated = validate_native_trace(bare, **trace_args, tool_policy=BASELINE_POLICY)
        self.assertEqual(len(validated['joins']), 4)
        with self.assertRaises(ValueError):
            validate_native_trace(
                bare, **{**trace_args, 'kind': 'operation'}, tool_policy=BASELINE_POLICY
            )
        with self.assertRaises(ValueError):
            validate_native_trace(bare, **trace_args, tool_policy='arbitrary')

    def test_rehashed_foreign_delivery_and_fake_view_receipts_cannot_pass(self):
        receipt = self.fixture.receipt
        receipt['native_input_delivery']['native_birth'] += 1
        self.rebuild()
        self.assertEqual(self.check()['execution_records']['verdict'], 'fail')
        receipt['native_input_delivery']['native_birth'] -= 1
        for field, forged in (('effective_view', {}), ('read_outcome_proofs', [])):
            receipt[field] = forged
            self.rebuild()
            self.assertEqual(self.check()['installation']['verdict'], 'fail')
            receipt.pop(field)

    def test_missing_delivery_and_unread_decisions_remain_unknown_and_candidate5_refuses(self):
        self.fixture.receipt['native_input_delivery'] = None
        self.rebuild()
        rows = self.check(reader=None)
        self.assertEqual(rows['native_input_delivery']['verdict'], 'unknown')
        self.assertEqual(rows['native_authorization']['verdict'], 'unknown')
        self.assertEqual(rows['completion']['verdict'], 'unknown')
        self.fixture.request['variant'] = 'candidate'
        self.assertEqual(self.check()['execution_records']['verdict'], 'fail')


class BaselineResultTests(unittest.TestCase):
    def setUp(self):
        store_case = trials_fixture.TrialStoreTests()
        store_case.setUp()
        self.addCleanup(store_case.doCleanups)
        self.f = store_case
        self.trials = store_case.trials
        self.owner = store_case.owner
        real_materialization = self.trials._materialization

        def as_version5(*args, **kwargs):
            return {**real_materialization(*args, **kwargs), 'version': 5}

        self.enterContext(patch.object(self.trials, '_materialization', side_effect=as_version5))
        self.row, self.token = store_case.prepared()
        self.identifier = self.row['trial_id']
        with closing(self.trials.store._conn()) as connection:
            raw_workspace = connection.execute(
                'SELECT workspace_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=1',
                (self.identifier,),
            ).fetchone()[0]
        self.workspace = json.loads(raw_workspace)
        self.manifest = self.trials.workspace.validate(self.workspace)
        self.pin = store_case.request['engine_config']
        self.profile = TrialProfile(
            {field: self.pin[field] for field in PIN_FIELDS},
            FixtureBroker(self.manifest['case']['fixtures'], self.manifest['grant_hash']),
            trial_system_prompt(self.manifest),
        )
        self.profile.bind_installation(self.manifest, self.workspace, CAPABILITY)
        self.prompt = user_prompt_for(self.manifest)
        with patch('improvement_native_profile.NativeProfileBinding', profile4.EngineeringBinding):
            self.profile.bind_native_runtime(object(), environment={}, user_prompt=self.prompt)
        self.profile.options(
            SimpleNamespace(cwd=self.workspace['path'], session_id=None, _on_stderr=lambda _: None)
        )
        self.results = TrialResults(self.trials)

    def lease(self):
        return {'expected_generation': self.row['generation'], 'lease_token': self.token}

    def observe_session(self):
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage

        session = 'baseline-session'
        events = self.profile.observe(
            SystemMessage('init', {'session_id': session, 'tools': trace_fixture.TOOLS[:1]})
        )
        events += self.profile.observe(
            AssistantMessage([], model=self.pin['model'], session_id=session)
        )
        events += self.profile.observe(
            ResultMessage('success', 1, 1, False, 1, session, result=self.content)
        )
        return events

    def prepare_trace(self, persist=True):
        system_prompt = self.profile.system_prompt
        provisional = baseline_trace(self.workspace, self.pin, system_prompt)
        self.profile._native_binding.delivery = trace_fixture.delivery(
            'trial', self.workspace, provisional, self.prompt, self.workspace['input_hash']
        )
        self.content = '{"value":"baseline 日本語"}\r\n'
        self.packets = baseline_trace(
            self.workspace, self.pin, system_prompt, self.observe_session()
        )
        set_worker_capability(self.packets, CAPABILITY)
        self.validated = validate_native_trace(
            self.packets,
            kind='trial',
            receipt=self.workspace,
            pin=self.pin,
            capability_hash=CAPABILITY,
            system_prompt=system_prompt,
            user_prompt=self.prompt,
            data_hash=self.workspace['input_hash'],
            tool_policy=BASELINE_POLICY,
        )
        self.scope = attempt_scope(
            kind='trial',
            brain_id=self.owner.brain_id,
            receipt=self.workspace,
            config_pin=self.pin,
            capability_hash=CAPABILITY,
        )
        self.row = self.trials.start_engine(self.owner, self.identifier, **self.lease())
        evidence = TrialEvidence(self.trials)
        for packet in self.packets:
            evidence.append(self.owner, self.identifier, packet, **self.lease())
        if not persist:
            return
        decisions = NativeImageDecisionStore(self.trials.assets)
        for joined in self.validated['joins']:
            decisions.persist(
                self.owner, joined, scope_hash=self.scope, current=lambda c, v: 'allow'
            )

    def stage(self):
        self.row = self.trials.stage_evaluation(self.owner, self.identifier, **self.lease())

    def live_guard(self):
        request = self.f.request
        guard = {key: request[key] for key in ('baseline_context_hash', 'target_generations')}
        for key in ('scope_hash', 'grant_hash', 'engine_config_hash'):
            guard[key] = request['pins'][key]
        return guard

    def finish(self):
        return self.results.finish(
            self.owner,
            self.identifier,
            capability_hash=CAPABILITY,
            live_guard=self.live_guard,
            checker_registry={},
            **self.lease(),
        )

    def test_actual_baseline_products_results_and_cold_history_authenticate_all_four_decisions(
        self,
    ):
        self.prepare_trace()
        self.stage()
        outcome = self.finish()
        self.assertEqual(outcome['status'], 'completed')
        artifact = self.trials.read_artifact(self.owner, self.identifier, 1)
        self.assertEqual(artifact.decode(), self.content)
        self.assertFalse(Path(self.workspace['path']).exists())
        report = self.results.read(self.owner, self.identifier, 1)
        mandatory = {row['id']: row for row in report['mandatory']}
        for key in ('installation', 'completion', 'native_authorization', 'native_input_delivery'):
            self.assertEqual(mandatory[key]['verdict'], 'pass', mandatory)
        self.assertEqual(mandatory['asset_observed_use']['verdict'], 'unknown')
        self.assertEqual(mandatory['actual_reasoning']['verdict'], 'unknown')
        self.assertEqual(report['version'], 1)
        self.assertEqual(len(report['native_decisions']), 4)
        with closing(self.trials.store._conn()) as connection:
            latest = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_image_decision' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        first_blob = json.loads(latest[0])['blob_hashes'][0]
        self.trials.blobs._path(self.owner.brain_id, first_blob).unlink()
        with self.assertRaises(AssetUnavailable):
            self.results.read(self.owner, self.identifier, 1)

    def test_missing_actual_baseline_decisions_refuses_products_and_keeps_call_running(self):
        self.prepare_trace(persist=False)
        with self.assertRaises(PermissionError):
            self.stage()
        call_id = self.row['attempts'][-1]['call_id']
        self.assertEqual(self.trials.ledger.get(call_id)['status'], 'running')

    def test_final_baseline_publication_rereads_original_decisions(self):
        self.prepare_trace()
        self.stage()
        import improvement_trial_results as results_module

        real_evaluate = results_module.EVAL.evaluate_trial
        corrupted = []

        def evaluate_then_flip_decision(*args, **kwargs):
            value = real_evaluate(*args, **kwargs)
            if corrupted:
                return value
            corrupted.append(True)
            last_join = self.validated['joins'][-1]
            key = 'native-image:' + IM._hash([self.scope, last_join['launch_nonce'], 'query'])
            with self.trials.store._Tx(self.trials.store) as connection:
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
            return value

        with (
            patch.object(
                results_module.EVAL, 'evaluate_trial', side_effect=evaluate_then_flip_decision
            ),
            self.assertRaises((PermissionError, AssetUnavailable, IM.ConflictError)),
        ):
            self.finish()
        self.assertTrue(corrupted)


Cases = runner_evidence.RunnerEvidenceCases


class BaselineRunnerTests(unittest.IsolatedAsyncioTestCase):
    kind = 'trial'

    def setUp(self):
        Cases.setUp(self)
        # Swap the earlier engineering view4 emitter for baseline5 on top of its original wrapped
        # materializer, so every real owner check still runs.
        wrapped = type(self.execution)._materialization.__get__(self.execution)

        def as_version5(*args, **kwargs):
            return {**wrapped(*args, **kwargs), 'version': 5}

        self.enterContext(patch.object(self.execution, '_materialization', side_effect=as_version5))

    guard = Cases.guard
    recorder = Cases.recorder
    adapter = Cases.adapter
    run_attempt = Cases.run_attempt
    rows = Cases.rows
    read = Cases.read
    call = Cases.call
    test_closing_global_sequence_and_usage = (
        Cases.test_active_raw_envelopes_and_closing_terminal_use_original_global_sequence
    )
    test_repeated_cancel_retains_original_closing_usage = (
        Cases.test_cancel_waits_for_closing_callback_and_keeps_usage_before_lock_release
    )
    test_revoked_closing_is_late_and_counted = (
        Cases.test_revoked_closing_batch_is_late_original_writer_history_not_current_success
    )


if __name__ == '__main__':
    unittest.main()
