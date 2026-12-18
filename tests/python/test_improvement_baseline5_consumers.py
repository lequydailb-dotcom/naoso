"""Consumers of native baseline5 traces, fed with synthetic captures.

Nothing here starts a native child or calls a provider.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import unittest
from contextlib import closing
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import improvement_store as IM
import improvement_trial_checks as checks
from improvement_sandbox import trial_system_prompt, _effective_hash, FixtureBroker
from improvement_native_trace_checks import validate_native_trace
from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
from improvement_trial_evidence import TrialEvidence
from improvement_trial_results import TrialResults
from improvement_claude import TrialProfile
from improvement_blobs import AssetUnavailable
import test_improvement_native_trace_checks as COUNT
import test_improvement_trial_checks as C
import test_improvement_trial_profile4 as P
import test_improvement_trials as T
import test_improvement_native_runner_evidence as R

BASELINE_POLICY = 'baseline_inline'
CAPABILITY = 'c' * 64
ALLOW_DECISION = {'decision': 'allow', 'durable_evidence_hash': 'a' * 64}
FIXTURE_MCP_CONFIG = {'mcpServers': {'fixture': {'type': 'sdk', 'name': 'fixture'}}}


def body_of(packets, packet_type, **match):
    """First packet body of `packet_type` whose fields equal `match`."""
    return next(
        packet['body']
        for packet in packets
        if packet['body']['type'] == packet_type
        and all(packet['body'].get(key) == value for key, value in match.items())
    )


def baseline_trace(workspace, pin, system_prompt, events=None):
    """A synthetic trial trace whose query dispatch was re-signed for the baseline tool policy."""
    packets = COUNT.trace('trial', workspace, pin, events, system_prompt)
    query = body_of(packets, 'dispatch_observed', purpose='query')
    baseline_tools = COUNT.TOOLS[:1]
    policy = {
        **COUNT.query_policy('trial', pin, workspace, system_prompt),
        'tool_policy': BASELINE_POLICY,
        'tools': baseline_tools,
    }
    query['dispatch']['argument_consistency'].update(
        tool_policy=BASELINE_POLICY,
        tools=baseline_tools,
        expected_hash=IM._hash(policy),
        mcp_config_hash=IM._hash(FIXTURE_MCP_CONFIG),
    )
    query['dispatch_hash'] = IM._hash(query['dispatch'])
    return packets


def set_capability(packets, capability):
    body_of(packets, 'worker_ready')['capability_hash'] = capability


def user_prompt(manifest):
    case = manifest['case']
    return IM._json(
        {
            'task': case['task'],
            'fixtures': [
                {key: item[key] for key in ('snapshot_id', 'source')} for item in case['fixtures']
            ],
        }
    )


class BaselineRecordChecksTests(unittest.TestCase):
    def setUp(self):
        fixture = C.TrialChecksTests()
        fixture.setUp()
        self.fixture = fixture
        # Promote the fixture to a version-5 manifest and receipt.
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
        fixture.receipt['native_input_delivery'] = COUNT.delivery(
            'trial',
            fixture.workspace,
            packets,
            user_prompt(fixture.manifest),
            fixture.workspace['input_hash'],
        )
        self.rebuild()

    def rebuild(self):
        """Re-embed the current receipt in the events and regenerate the trace from them."""
        fixture = self.fixture
        receipt_hash = IM._hash(fixture.receipt)
        fixture.events = [
            {**event, 'receipt': fixture.receipt, 'hash': receipt_hash}
            if event['type'] == 'installation_receipt'
            else event
            for event in fixture.events
        ]
        self.packets = baseline_trace(
            fixture.workspace,
            fixture.request['engine_config'],
            trial_system_prompt(fixture.manifest),
            fixture.events,
        )
        set_capability(self.packets, fixture.capability)

    def check(self, reader=lambda _: ALLOW_DECISION):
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

    def verdict(self, row_id, **options):
        return self.check(**options)[row_id]['verdict']

    def test_baseline5_records_require_exact_receipt_and_delivery_without_claiming_read_or_reasoning(
        self,
    ):
        rows = self.check()
        proven = (
            'materialization',
            'workspace_binding',
            'installation',
            'tool_inventory',
            'native_trace',
            'native_authorization',
            'native_input_delivery',
            'completion',
        )
        for name in proven:
            self.assertEqual(rows[name]['verdict'], 'pass', rows)
        # A trace alone cannot show the asset was read or reasoned about.
        for name in ('asset_observed_use', 'actual_reasoning', 'native_qualification'):
            self.assertEqual(rows[name]['verdict'], 'unknown')
        delivery = rows['native_input_delivery']['evidence']
        self.assertEqual(delivery['provider_acceptance'], 'unknown')

    def test_baseline_policy_requires_explicit_trial_selection_and_refuses_operation_or_pinned_default(
        self,
    ):
        fixture = self.fixture
        trace_args = dict(
            kind='trial',
            receipt=fixture.workspace,
            pin=fixture.request['engine_config'],
            capability_hash=fixture.capability,
            system_prompt=trial_system_prompt(fixture.manifest),
            user_prompt='unused',
            data_hash=fixture.workspace['input_hash'],
        )
        # Without an explicit tool policy the baseline trace is refused.
        with self.assertRaises(ValueError):
            validate_native_trace(self.packets, **trace_args)
        # Build the trace without the installation event, so a delivery error cannot mask the
        # policy check being tested.
        packets = baseline_trace(
            fixture.workspace,
            fixture.request['engine_config'],
            trial_system_prompt(fixture.manifest),
        )
        set_capability(packets, fixture.capability)
        accepted = validate_native_trace(packets, **trace_args, tool_policy=BASELINE_POLICY)
        self.assertEqual(len(accepted['joins']), 4)
        with self.assertRaises(ValueError):
            validate_native_trace(
                packets, **{**trace_args, 'kind': 'operation'}, tool_policy=BASELINE_POLICY
            )
        with self.assertRaises(ValueError):
            validate_native_trace(packets, **trace_args, tool_policy='arbitrary')

    def test_rehashed_foreign_delivery_and_fake_view_receipts_cannot_pass(self):
        receipt = self.fixture.receipt
        receipt['native_input_delivery']['native_birth'] += 1
        self.rebuild()
        self.assertEqual(self.verdict('execution_records'), 'fail')
        receipt['native_input_delivery']['native_birth'] -= 1
        for field, forged in (('effective_view', {}), ('read_outcome_proofs', [])):
            receipt[field] = forged
            self.rebuild()
            self.assertEqual(self.verdict('installation'), 'fail')
            receipt.pop(field)

    def test_missing_delivery_and_unread_decisions_remain_unknown_and_candidate5_refuses(self):
        self.fixture.receipt['native_input_delivery'] = None
        self.rebuild()
        rows = self.check(reader=None)
        self.assertEqual(rows['native_input_delivery']['verdict'], 'unknown')
        self.assertEqual(rows['native_authorization']['verdict'], 'unknown')
        self.assertEqual(rows['completion']['verdict'], 'unknown')
        self.fixture.request['variant'] = 'candidate'
        self.assertEqual(self.verdict('execution_records'), 'fail')


class BaselineResultTests(unittest.TestCase):
    def setUp(self):
        store_fixture = T.TrialStoreTests()
        store_fixture.setUp()
        self.addCleanup(store_fixture.doCleanups)
        self.f = store_fixture
        self.trials = store_fixture.trials
        self.owner = store_fixture.owner
        real_materialization = self.trials._materialization
        self.enterContext(
            patch.object(
                self.trials,
                '_materialization',
                side_effect=lambda *a, **kw: {**real_materialization(*a, **kw), 'version': 5},
            )
        )
        self.row, self.token = store_fixture.prepared()
        self.identifier = self.row['trial_id']
        with closing(self.trials.store._conn()) as connection:
            stored = connection.execute(
                'SELECT workspace_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=1',
                (self.identifier,),
            ).fetchone()[0]
        self.workspace = json.loads(stored)
        self.manifest = self.trials.workspace.validate(self.workspace)
        self.pin = store_fixture.request['engine_config']
        engine_fields = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
        self.profile = TrialProfile(
            {key: self.pin[key] for key in engine_fields},
            FixtureBroker(self.manifest['case']['fixtures'], self.manifest['grant_hash']),
            trial_system_prompt(self.manifest),
        )
        self.profile.bind_installation(self.manifest, self.workspace, CAPABILITY)
        self.prompt = user_prompt(self.manifest)
        with patch('improvement_native_profile.NativeProfileBinding', P.EngineeringBinding):
            self.profile.bind_native_runtime(object(), environment={}, user_prompt=self.prompt)
        self.profile.options(
            SimpleNamespace(cwd=self.workspace['path'], session_id=None, _on_stderr=lambda _: None)
        )
        self.results = TrialResults(self.trials)

    def lease(self):
        return {'expected_generation': self.row['generation'], 'lease_token': self.token}

    def observed_events(self):
        from claude_agent_sdk import SystemMessage, AssistantMessage, ResultMessage

        session = 'baseline-session'
        messages = (
            SystemMessage('init', {'session_id': session, 'tools': COUNT.TOOLS[:1]}),
            AssistantMessage([], model=self.pin['model'], session_id=session),
            ResultMessage('success', 1, 1, False, 1, session, result=self.content),
        )
        events = []
        for message in messages:
            events += self.profile.observe(message)
        return events

    def prepare_trace(self, persist=True):
        provisional = baseline_trace(self.workspace, self.pin, self.profile.system_prompt)
        self.profile._native_binding.delivery = COUNT.delivery(
            'trial', self.workspace, provisional, self.prompt, self.workspace['input_hash']
        )
        self.content = '{"value":"baseline 日本語"}\r\n'
        self.packets = baseline_trace(
            self.workspace, self.pin, self.profile.system_prompt, self.observed_events()
        )
        set_capability(self.packets, CAPABILITY)
        self.validated = validate_native_trace(
            self.packets,
            kind='trial',
            receipt=self.workspace,
            pin=self.pin,
            capability_hash=CAPABILITY,
            system_prompt=self.profile.system_prompt,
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
        for joined in self.validated['joins']:
            NativeImageDecisionStore(self.trials.assets).persist(
                self.owner, joined, scope_hash=self.scope, current=lambda c, v: 'allow'
            )

    def stage(self):
        self.row = self.trials.stage_evaluation(self.owner, self.identifier, **self.lease())

    def live_pins(self):
        request = self.f.request
        return {
            **{key: request[key] for key in ('baseline_context_hash', 'target_generations')},
            **{
                key: request['pins'][key]
                for key in ('scope_hash', 'grant_hash', 'engine_config_hash')
            },
        }

    def finish(self):
        return self.results.finish(
            self.owner,
            self.identifier,
            **self.lease(),
            capability_hash=CAPABILITY,
            live_guard=self.live_pins,
            checker_registry={},
        )

    def test_actual_baseline_products_outcomes_and_cold_history_authenticate_all_four_decisions(
        self,
    ):
        self.prepare_trace()
        self.stage()
        self.assertEqual(self.finish()['status'], 'completed')
        artifact = self.trials.read_artifact(self.owner, self.identifier, 1).decode()
        self.assertEqual(artifact, self.content)
        self.assertFalse(Path(self.workspace['path']).exists())
        report = self.results.read(self.owner, self.identifier, 1)
        rows = {row['id']: row for row in report['mandatory']}
        for key in ('installation', 'completion', 'native_authorization', 'native_input_delivery'):
            self.assertEqual(rows[key]['verdict'], 'pass', rows)
        self.assertEqual(rows['asset_observed_use']['verdict'], 'unknown')
        self.assertEqual(rows['actual_reasoning']['verdict'], 'unknown')
        self.assertEqual(report['version'], 1)
        self.assertEqual(len(report['native_decisions']), 4)
        # Remove the blob behind the latest decision: a cold re-read must now refuse.
        with closing(self.trials.store._conn()) as connection:
            latest = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_image_decision' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        blob_hash = json.loads(latest[0])['blob_hashes'][0]
        self.trials.blobs._path(self.owner.brain_id, blob_hash).unlink()
        with self.assertRaises(AssetUnavailable):
            self.results.read(self.owner, self.identifier, 1)

    def test_missing_actual_baseline_decisions_refuses_products_and_keeps_call_running(self):
        self.prepare_trace(persist=False)
        with self.assertRaises(PermissionError):
            self.stage()
        last_call = self.row['attempts'][-1]['call_id']
        self.assertEqual(self.trials.ledger.get(last_call)['status'], 'running')

    def test_final_baseline_publication_rereads_original_decisions(self):
        self.prepare_trace()
        self.stage()
        import improvement_trial_results as outcomes_module

        real_evaluate = outcomes_module.EVAL.evaluate_trial
        tampered = [False]

        def evaluate_then_flip_decision(*args, **kwargs):
            value = real_evaluate(*args, **kwargs)
            if tampered[0]:
                return value
            tampered[0] = True
            # Rewrite the stored query decision to 'deny' after evaluation has read it.
            joined = self.validated['joins'][-1]
            key = 'native-image:' + IM._hash([self.scope, joined['launch_nonce'], 'query'])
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
                outcomes_module.EVAL, 'evaluate_trial', side_effect=evaluate_then_flip_decision
            ),
            self.assertRaises((PermissionError, AssetUnavailable, IM.ConflictError)),
        ):
            self.finish()
        self.assertTrue(tampered[0])


class BaselineRunnerTests(unittest.IsolatedAsyncioTestCase):
    kind = 'trial'

    def setUp(self):
        R.RunnerEvidenceCases.setUp(self)
        # Swap the engineering view4 emitter for baseline5 by wrapping its original
        # materializer, so every real owner check still runs.
        real_materialization = type(self.execution)._materialization.__get__(self.execution)
        self.enterContext(
            patch.object(
                self.execution,
                '_materialization',
                side_effect=lambda *a, **kw: {**real_materialization(*a, **kw), 'version': 5},
            )
        )

    guard = R.RunnerEvidenceCases.guard
    recorder = R.RunnerEvidenceCases.recorder
    adapter = R.RunnerEvidenceCases.adapter
    run_attempt = R.RunnerEvidenceCases.run_attempt
    rows = R.RunnerEvidenceCases.rows
    read = R.RunnerEvidenceCases.read
    call = R.RunnerEvidenceCases.call
    test_closing_global_sequence_and_usage = R.RunnerEvidenceCases.test_active_raw_envelopes_and_closing_terminal_use_original_global_sequence
    test_repeated_cancel_retains_untouched_closing_usage = R.RunnerEvidenceCases.test_cancel_waits_for_closing_callback_and_keeps_usage_before_lock_release
    test_revoked_closing_is_late_and_counted = R.RunnerEvidenceCases.test_revoked_closing_batch_is_late_original_writer_history_not_current_success


if __name__ == '__main__':
    unittest.main()
