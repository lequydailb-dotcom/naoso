"""Baseline trials through the real worker and parent routes.

Engineering seams stand in for the native child process; no real child is started.
"""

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

BASELINE_POLICY = 'baseline_inline'
BASELINE_ARTIFACT = {'type': 'artifact', 'content': 'Baseline output\r\n'}
# Fields of an image observation that are not part of its hashed material.
IMAGE_ENVELOPE = ('version', 'type', 'sequence', 'observation_hash')


def recorded_order():
    return routes.EngineeringSession.order


async def ignore_closing(packets):
    pass


class BaselineWorkerTests(unittest.TestCase):
    setUp = routes.StartupRoutesTests.setUp

    def payload(self):
        fixture = profile_fixture.TrialProfileFiveTests()
        profile, _, _, receipt = fixture.installation()
        self.addCleanup(fixture.doCleanups)
        return {
            'version': 1,
            'config_pin': profile.pin,
            'workspace_root': str(Path(receipt['path']).parents[1]),
            'receipt': receipt,
            'capability_hash': 'c' * 64,
        }

    def execute(self):
        """Run one baseline request through worker.run_request with a scripted engine."""
        payload = self.payload()
        packet = routes.wire.startup('trial')
        packet['request'] = payload
        session = routes.EngineeringSession(packet, namespace='trial')
        case = self

        class ScriptedEngine:
            def __init__(self, **kwargs):
                self.cwd = kwargs['cwd']
                self.session_id = None
                self._on_stderr = lambda _: None

            async def query(self, prompt):
                # By query time the engine must see only the private fixture tool.
                options = self.trial_profile.options(self)
                case.assertEqual(options.allowed_tools, ['mcp__fixture__fixture_read'])
                case.assertEqual(set(options.mcp_servers), {'fixture'})
                binding_args = self.trial_profile._native_binding.arguments
                case.assertEqual(binding_args['query_policy']['tool_policy'], BASELINE_POLICY)
                await self.trial_profile.before_query()
                recorded_order().append('user_query')
                yield dict(BASELINE_ARTIFACT)

        async def adopt_and_run():
            await session.adopt()
            await worker.run_request(
                payload,
                AsyncMock(side_effect=AssertionError('foreign ACK')),
                AsyncMock(side_effect=AssertionError('foreign emit')),
                engine_factory=ScriptedEngine,
                native_session=session,
            )

        with (
            patch.object(routes.native, 'NativeWorkerSessionV2', routes.EngineeringSession),
            patch.object(claude, 'ClaudeTrialAdapter', routes.EngineeringAdapter),
            patch(
                'improvement_native_profile.NativeProfileBinding', view_fixture.EngineeringBinding
            ),
            patch.object(
                worker, '_sdk_hidden_processes', side_effect=AssertionError('legacy process shim')
            ),
        ):
            asyncio.run(adopt_and_run())
        return session

    def test_actual_baseline_worker_binds_private_ack_fixture_only_and_closes_prior_complete(self):
        session = self.execute()
        order = recorded_order()
        must_precede = (
            ('static_admission', 'guarded_preflight'),
            ('verified_observation', 'worker_ready'),
            ('accounting_ack', 'user_query'),
            ('runtime_close', 'worker_complete'),
        )
        for earlier, later in must_precede:
            self.assertLess(order.index(earlier), order.index(later))
        self.assertEqual(session.events[-2]['event'], BASELINE_ARTIFACT)

    def test_wrong_typed_ack_prevents_baseline_query_and_completion(self):
        routes.EngineeringSession.wrong_ack = True
        with self.assertRaisesRegex(ValueError, 'trial_engine_start_not_acknowledged'):
            self.execute()
        self.assertNotIn('user_query', recorded_order())
        self.assertNotIn('worker_complete', recorded_order())

    def test_unproven_baseline_runtime_drain_prevents_completion(self):
        routes.EngineeringSession.close_failure = True
        with self.assertRaises(OSError):
            self.execute()
        self.assertIn('user_query', recorded_order())
        self.assertNotIn('worker_complete', recorded_order())

    def test_baseline5_refuses_legacy_entry_before_unguarded_verifier(self):
        legacy_call = worker.run_request(
            self.payload(),
            AsyncMock(),
            AsyncMock(),
            adapter_factory=routes.EngineeringAdapter,
            engine_factory=lambda **kw: self.fail('legacy engine constructed'),
        )
        with self.assertRaisesRegex(ValueError, 'native_worker_required'):
            asyncio.run(legacy_call)
        self.assertEqual(recorded_order(), [])


class BaselineAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_baseline_workspace_routes_exact_prompt_and_policy_without_legacy_launch(
        self,
    ):
        fixture = profile_fixture.TrialProfileFiveTests()
        _profile, _, manifest, receipt = fixture.installation()
        self.addCleanup(fixture.doCleanups)
        pin = parent_fixture.sdk_fixture.pin()
        workspace_root = Path(receipt['path']).parents[1]
        workspace = TrialWorkspace(workspace_root)
        manifest['engine_config_hash'] = _hash(pin)
        receipt = workspace.prepare('baseline-route', 1, manifest)
        self.addCleanup(workspace.cleanup, 'baseline-route', 1)
        boundary_calls = []
        marker = {'version': 2, 'body': {'type': 'engineering_passthrough'}}

        class RecordingBoundary:
            async def execute(self, *args, **kwargs):
                boundary_calls.append((args, kwargs))
                yield marker

        async def before_start():
            raise AssertionError('accounting moved outside host')

        adapter = claude.ClaudeTrialAdapter(
            pin, workspace_root=Path(receipt['path']).parents[1], before_engine_start=before_start
        )
        adapter._native_boundary = RecordingBoundary()
        request = {
            'version': 1,
            'trial_id': receipt['trial_id'],
            'attempt': receipt['attempt'],
            'deadline_at': time.time() + 60,
            'engine_config_hash': _hash(pin),
            'capability_hash': 'c' * 64,
        }
        with patch(
            'improvement_native_transport.execute_worker',
            side_effect=AssertionError('legacy launch'),
        ):
            yielded = [
                packet
                async for packet in adapter.execute(
                    request, receipt, on_closing_observations=ignore_closing
                )
            ]
        # The marker passes through untouched, as the very same object.
        self.assertEqual(yielded, [marker])
        self.assertIs(yielded[0], marker)
        args, options = boundary_calls[0]
        self.assertEqual(args, ('trial', request, receipt))
        self.assertEqual(options['system_prompt'], trial_system_prompt(manifest))
        self.assertEqual(options['tool_policy'], BASELINE_POLICY)
        self.assertIs(options['before_engine_start'], before_start)
        self.assertIs(options['on_closing_observations'], ignore_closing)


class BaselineParentTests(unittest.IsolatedAsyncioTestCase):
    setUp = parent_fixture.NativeParentTests.setUp
    current = parent_fixture.NativeParentTests.current
    boundary = parent_fixture.NativeParentTests.boundary
    launch = parent_fixture.NativeParentTests.launch
    records = parent_fixture.NativeParentTests.records

    def baseline_query_policy(self, kind, receipt):
        return {
            **captures.query_policy(kind, self.pin, receipt, 'baseline system'),
            'tools': captures.TOOLS[:1],
            'tool_policy': BASELINE_POLICY,
        }

    def rebind_join(self, joined, options, nonces, kind, receipt):
        """Re-sign an engineering join so it carries the baseline policy and this launch."""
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
            policy = self.baseline_query_policy(kind, receipt)
            dispatch['argument_consistency'].update(
                tools=policy['tools'],
                tool_policy=BASELINE_POLICY,
                expected_hash=_hash(policy),
                mcp_config_hash=_hash(
                    {'mcpServers': {'fixture': {'type': 'sdk', 'name': 'fixture'}}}
                ),
            )
        dispatch['environment_hash'] = _hash(environment)
        joined['dispatch_hash'] = _hash(dispatch)
        image = joined['image']
        material = {key: value for key, value in image.items() if key not in IMAGE_ENVELOPE}
        digest = hashlib.sha256(captures.G.canonical(material, ascii=True)).hexdigest()
        joined['observation_hash'] = image['observation_hash'] = digest

    async def test_actual_parent_keeps_four_durable_allows_and_untouched_closing_callback(self):
        from improvement_native_decisions import attempt_scope, NativeImageDecisionStore

        workspace = {
            'trial_id': 'baseline-genuine',
            'attempt': 1,
            'input_hash': 'c' * 64,
            'path': str(self.root),
        }
        request = {'deadline_at': time.time() + 60, 'capability_hash': 'd' * 64}
        allowed_joins = []
        closing_packets = []

        async def before_start():
            pass

        async def collect_closing(packets):
            closing_packets.extend(packets)

        async def fake_worker(kind, actual_request, receipt, **options):
            self.assertEqual(kind, 'trial')
            self.assertEqual(actual_request, request)
            self.assertIs(options['before_engine_start'], before_start)
            self.assertEqual(options['environment'], worker_environment(self.root))
            packets = captures.trace(kind, receipt, self.pin, system_prompt='baseline system')
            # This unit leaves the trace parser as it is: take its engineering joins, bind the
            # baseline policy onto them, then let the real parent persist and check them.
            # Consuming the result belongs to a later unit.
            outcome = captures.trace_checks.validate_native_trace(
                packets,
                kind=kind,
                receipt=receipt,
                pin=self.pin,
                capability_hash='d' * 64,
                system_prompt='baseline system',
                user_prompt='user',
                data_hash=receipt['input_hash'],
            )
            nonces = {value['purpose']: value['nonce'] for value in options['invocations']}
            for joined in outcome['joins']:
                self.rebind_join(joined, options, nonces, kind, receipt)
                decision = await options['persist_before_allow'](joined)
                self.assertEqual(decision['decision'], 'allow')
                allowed_joins.append(copy.deepcopy(joined))
            try:
                yield packets[-2]
            finally:
                await options['on_closing_observations']((packets[-1],))

        with (
            patch.object(self.m, 'qualified_launch', side_effect=self.launch),
            patch.object(self.m, 'execute_worker_v2', side_effect=fake_worker),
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
                    tool_policy=BASELINE_POLICY,
                    on_closing_observations=collect_closing,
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
        decision_rows = [r for r in self.records() if r['operation'] == 'native_image_decision']
        self.assertEqual(len(decision_rows), 4)
        decisions = NativeImageDecisionStore(self.store)
        for joined in allowed_joins:
            stored = decisions.read(self.owner, joined, scope_hash=scope)
            self.assertEqual(stored['decision'], 'allow')
            # The allow is bound to this attempt's scope and is unreadable from another one.
            with self.assertRaises(PermissionError):
                NativeImageDecisionStore(self.store).read(self.owner, joined, scope_hash=self.scope)

    async def test_operation_and_unknown_policy_refuse_prior_admission_or_release(self):
        rejected = (
            ('operation', BASELINE_POLICY),
            ('trial', 'fixture_only'),
            ('trial', 'arbitrary'),
        )
        for kind, policy in rejected:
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
                        on_closing_observations=ignore_closing,
                    )
                ]
        # Refused before anything was launched or recorded.
        self.assertEqual(self.calls, [])
        self.assertEqual(self.records(), [])


if __name__ == '__main__':
    unittest.main()
