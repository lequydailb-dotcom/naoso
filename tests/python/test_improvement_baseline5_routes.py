"""The real baseline worker and parent routes, run against engineering seams with no native child."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import improvement_claude as claude
import improvement_worker as worker
from improvement_store import _hash
from improvement_sandbox import TrialWorkspace, trial_system_prompt, worker_environment
import test_improvement_startup2_routes as routes
import test_improvement_trial_profile5 as profile_fixture
import test_improvement_trial_profile4 as view_fixture
import test_improvement_native_parent as parent_fixture
import test_improvement_native_trace_checks as captures

BASELINE_OUTPUT = {'type': 'artifact', 'content': 'Baseline output\r\n'}
FIXTURE_TOOL = 'mcp__fixture__fixture_read'
IMAGE_HASH_EXCLUDED = ('version', 'type', 'sequence', 'observation_hash')


def installed_profile(case):
    fixture = profile_fixture.TrialProfileFiveTests()
    installation = fixture.installation()
    case.addCleanup(fixture.doCleanups)
    return installation


class BaselineWorkerTests(unittest.TestCase):
    setUp = routes.StartupRoutesTests.setUp

    def worker_payload(self):
        profile, _, _, receipt = installed_profile(self)
        return {
            'version': 1,
            'config_pin': profile.pin,
            'workspace_root': str(Path(receipt['path']).parents[1]),
            'receipt': receipt,
            'capability_hash': 'c' * 64,
        }

    def run_worker(self):
        request_payload = self.worker_payload()
        packet = routes.wire.startup('trial')
        packet['request'] = request_payload
        session = routes.EngineeringSession(packet, namespace='trial')
        case = self

        class BaselineEngine:
            def __init__(self, **kwargs):
                self.cwd = kwargs['cwd']
                self.session_id = None
                self._on_stderr = lambda _line: None

            async def query(self, prompt):
                options = self.trial_profile.options(self)
                case.assertEqual(options.allowed_tools, [FIXTURE_TOOL])
                case.assertEqual(set(options.mcp_servers), {'fixture'})
                query_policy = self.trial_profile._native_binding.arguments['query_policy']
                case.assertEqual(query_policy['tool_policy'], 'baseline_inline')
                await self.trial_profile.before_query()
                routes.EngineeringSession.order.append('user_query')
                yield dict(BASELINE_OUTPUT)

        async def drive():
            await session.adopt()
            await worker.run_request(
                request_payload,
                AsyncMock(side_effect=AssertionError('foreign ACK')),
                AsyncMock(side_effect=AssertionError('foreign emit')),
                engine_factory=BaselineEngine,
                native_session=session,
            )

        legacy_shim = AssertionError('legacy process shim')
        with (
            patch.object(routes.native, 'NativeWorkerSessionV2', routes.EngineeringSession),
            patch.object(claude, 'ClaudeTrialAdapter', routes.EngineeringAdapter),
            patch(
                'improvement_native_profile.NativeProfileBinding', view_fixture.EngineeringBinding
            ),
            patch.object(worker, '_sdk_hidden_processes', side_effect=legacy_shim),
        ):
            asyncio.run(drive())
        return session

    def test_actual_baseline_worker_binds_private_ack_fixture_only_and_closes_before_complete(self):
        session = self.run_worker()
        order = routes.EngineeringSession.order
        must_precede = (
            ('static_admission', 'guarded_preflight'),
            ('verified_observation', 'worker_ready'),
            ('accounting_ack', 'user_query'),
            ('runtime_close', 'worker_complete'),
        )
        for earlier, later in must_precede:
            self.assertLess(order.index(earlier), order.index(later))
        self.assertEqual(session.events[-2]['event'], BASELINE_OUTPUT)

    def test_wrong_typed_ack_prevents_baseline_query_and_completion(self):
        routes.EngineeringSession.wrong_ack = True
        with self.assertRaisesRegex(ValueError, 'trial_engine_start_not_acknowledged'):
            self.run_worker()
        order = routes.EngineeringSession.order
        self.assertNotIn('user_query', order)
        self.assertNotIn('worker_complete', order)

    def test_unproven_baseline_runtime_drain_prevents_completion(self):
        routes.EngineeringSession.close_failure = True
        with self.assertRaises(OSError):
            self.run_worker()
        order = routes.EngineeringSession.order
        self.assertIn('user_query', order)
        self.assertNotIn('worker_complete', order)

    def test_baseline5_refuses_legacy_entry_before_unguarded_verifier(self):
        legacy_call = worker.run_request(
            self.worker_payload(),
            AsyncMock(),
            AsyncMock(),
            adapter_factory=routes.EngineeringAdapter,
            engine_factory=lambda **kwargs: self.fail('legacy engine constructed'),
        )
        with self.assertRaisesRegex(ValueError, 'native_worker_required'):
            asyncio.run(legacy_call)
        self.assertEqual(routes.EngineeringSession.order, [])


class BaselineAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_baseline_workspace_routes_exact_prompt_and_policy_without_legacy_launch(
        self,
    ):
        profile, _, manifest, receipt = installed_profile(self)
        sdk_pin = parent_fixture.sdk_fixture.pin()
        trial_workspace = TrialWorkspace(Path(receipt['path']).parents[1])
        manifest['engine_config_hash'] = _hash(sdk_pin)
        receipt = trial_workspace.prepare('baseline-route', 1, manifest)
        self.addCleanup(trial_workspace.cleanup, 'baseline-route', 1)
        boundary_calls = []
        marker = {'version': 2, 'body': {'type': 'engineering_passthrough'}}

        class RecordingBoundary:
            async def execute(self, *args, **kwargs):
                boundary_calls.append((args, kwargs))
                yield marker

        async def before_start():
            raise AssertionError('accounting moved outside host')

        async def on_closing(packets):
            pass

        adapter = claude.ClaudeTrialAdapter(
            sdk_pin,
            workspace_root=Path(receipt['path']).parents[1],
            before_engine_start=before_start,
        )
        adapter._native_boundary = RecordingBoundary()
        request = {
            'version': 1,
            'trial_id': receipt['trial_id'],
            'attempt': receipt['attempt'],
            'deadline_at': time.time() + 60,
            'engine_config_hash': _hash(sdk_pin),
            'capability_hash': 'c' * 64,
        }
        legacy_launch = AssertionError('legacy launch')
        with patch('improvement_native_transport.execute_worker', side_effect=legacy_launch):
            produced = [
                packet
                async for packet in adapter.execute(
                    request, receipt, on_closing_observations=on_closing
                )
            ]
        self.assertEqual(produced, [marker])
        self.assertIs(produced[0], marker)
        args, options = boundary_calls[0]
        self.assertEqual(args, ('trial', request, receipt))
        self.assertEqual(options['system_prompt'], trial_system_prompt(manifest))
        self.assertEqual(options['tool_policy'], 'baseline_inline')
        self.assertIs(options['before_engine_start'], before_start)
        self.assertIs(options['on_closing_observations'], on_closing)


class BaselineParentTests(unittest.IsolatedAsyncioTestCase):
    setUp = parent_fixture.NativeParentTests.setUp
    current = parent_fixture.NativeParentTests.current
    boundary = parent_fixture.NativeParentTests.boundary
    launch = parent_fixture.NativeParentTests.launch
    records = parent_fixture.NativeParentTests.records

    def rebind_join(self, joined, kind, receipt, options):
        """Bind one engineering join to this launch and to the baseline policy."""
        nonces = {
            invocation['purpose']: invocation['nonce'] for invocation in options['invocations']
        }
        joined['launch_nonce'] = joined['image']['launch_nonce'] = options['launch_nonce']
        joined['nonce'] = joined['image']['nonce'] = nonces[joined['purpose']]
        dispatch = joined['dispatch']
        environment = options['environment']
        if joined['purpose'] == 'query':
            environment = {
                **environment,
                'CLAUDE_CODE_ENTRYPOINT': 'sdk-py',
                'CLAUDE_AGENT_SDK_VERSION': self.pin['sdk_version'],
                'PWD': receipt['path'],
            }
            policy = {
                **captures.query_policy(kind, self.pin, receipt, 'baseline system'),
                'tools': captures.TOOLS[:1],
                'tool_policy': 'baseline_inline',
            }
            fixture_servers = {'mcpServers': {'fixture': {'type': 'sdk', 'name': 'fixture'}}}
            dispatch['argument_consistency'].update(
                tools=policy['tools'],
                tool_policy='baseline_inline',
                expected_hash=_hash(policy),
                mcp_config_hash=_hash(fixture_servers),
            )
        dispatch['environment_hash'] = _hash(environment)
        joined['dispatch_hash'] = _hash(dispatch)
        image = joined['image']
        material = {key: value for key, value in image.items() if key not in IMAGE_HASH_EXCLUDED}
        digest = hashlib.sha256(captures.G.canonical(material, ascii=True)).hexdigest()
        joined['observation_hash'] = image['observation_hash'] = digest

    async def test_actual_parent_keeps_four_durable_allows_and_original_closing_callback(self):
        from improvement_native_decisions import attempt_scope, NativeImageDecisionStore

        workspace = {
            'trial_id': 'baseline-genuine',
            'attempt': 1,
            'input_hash': 'c' * 64,
            'path': str(self.root),
        }
        request = {'capability_hash': 'd' * 64, 'deadline_at': time.time() + 60}
        allowed_joins = []
        closing_packets = []

        async def before_start():
            pass

        async def on_closing(packets):
            closing_packets.extend(packets)

        async def fake_execution(kind, actual_request, receipt, **options):
            self.assertEqual(kind, 'trial')
            self.assertEqual(actual_request, request)
            self.assertIs(options['before_engine_start'], before_start)
            self.assertEqual(options['environment'], worker_environment(self.root))
            packets = captures.trace(kind, receipt, self.pin, system_prompt='baseline system')
            # The existing trace parser does not change in this route unit. Take the engineering
            # joins, then bind the baseline policy before the real parent's persistence and current
            # checks. Consuming the result is a later unit.
            validated = captures.trace_checks.validate_native_trace(
                packets,
                kind=kind,
                receipt=receipt,
                pin=self.pin,
                capability_hash='d' * 64,
                system_prompt='baseline system',
                user_prompt='user',
                data_hash=receipt['input_hash'],
            )
            for joined in validated['joins']:
                self.rebind_join(joined, kind, receipt, options)
                decision = await options['persist_before_allow'](joined)
                self.assertEqual(decision['decision'], 'allow')
                allowed_joins.append(copy.deepcopy(joined))
            try:
                yield packets[-2]
            finally:
                await options['on_closing_observations']((packets[-1],))

        with (
            patch.object(self.m, 'qualified_launch', side_effect=self.launch),
            patch.object(self.m, 'execute_worker_v2', side_effect=fake_execution),
        ):
            delivered = [
                packet
                async for packet in self.boundary().execute(
                    'trial',
                    request,
                    workspace,
                    adapter=self.adapter,
                    workspace_root=self.root,
                    brain_id='brain-a',
                    before_engine_start=before_start,
                    system_prompt='baseline system',
                    tool_policy='baseline_inline',
                    on_closing_observations=on_closing,
                )
            ]
        self.assertEqual(delivered[0]['body']['type'], 'worker_complete')
        self.assertEqual(closing_packets[0]['body']['type'], 'drained')
        scope = attempt_scope(
            kind='trial',
            brain_id='brain-a',
            receipt=workspace,
            config_pin=self.pin,
            capability_hash=request['capability_hash'],
        )
        self.assertEqual(len(allowed_joins), 4)
        decisions = [
            record for record in self.records() if record['operation'] == 'native_image_decision'
        ]
        self.assertEqual(len(decisions), 4)
        decision_store = NativeImageDecisionStore(self.store)
        for joined in allowed_joins:
            self.assertEqual(
                decision_store.read(self.owner, joined, scope_hash=scope)['decision'], 'allow'
            )
            with self.assertRaises(PermissionError):
                decision_store.read(self.owner, joined, scope_hash=self.scope)

    async def test_operation_and_unknown_policy_refuse_before_admission_or_release(self):
        async def on_closing(packets):
            pass

        refused_combinations = (
            ('operation', 'baseline_inline'),
            ('trial', 'fixture_only'),
            ('trial', 'arbitrary'),
        )
        for kind, policy in refused_combinations:
            with (
                self.subTest(kind=kind, policy=policy),
                self.assertRaisesRegex(ValueError, 'native_parent_query_policy_invalid'),
            ):
                [
                    packet
                    async for packet in self.boundary().execute(
                        kind,
                        {},
                        {},
                        adapter=self.adapter,
                        workspace_root=self.root,
                        brain_id='brain-a',
                        before_engine_start=AsyncMock(),
                        system_prompt='system',
                        tool_policy=policy,
                        on_closing_observations=on_closing,
                    )
                ]
        self.assertEqual(self.calls, [])
        self.assertEqual(self.records(), [])


if __name__ == '__main__':
    unittest.main()
