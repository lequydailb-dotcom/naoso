"""startup2 worker routing and step ordering, driven through an engineering session and runtime.

The real worker modules decide the route; the session, runtime and adapter below are stand-ins
that only record what happened, so no native engine is ever called. Other test files import
`EngineeringSession`, `EngineeringAdapter`, `StartupRoutesTests.setUp`, `wire` and `native` from
here, so those names stay put.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import io
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import improvement_native_worker as native
import improvement_worker as trial_worker
import improvement_operation_worker as operation_worker
import improvement_claude as claude
from improvement_native_protocol import encode_startup2
from improvement_store import _json
import test_improvement_native_protocol as wire
import test_improvement_trial_profile4 as profile_fixture
import test_improvement_operation_profile2 as operation_fixture

# Receipt fields the private ACK must echo back, per namespace.
ACK_FIELDS = {
    'trial': ('trial_id', 'attempt', 'input_hash'),
    'operation': ('operation_id', 'attempt', 'role', 'purpose', 'input_hash'),
}
SUCCESSFUL_PREFLIGHT_ORDER = [
    'adopt',
    'static_admission',
    'guarded_preflight',
    'verified_observation',
    'runtime_close',
    'preflight_complete',
    'session_close',
]
EXACT_ARTIFACT = {'type': 'artifact', 'content': 'Exact output\r\n'}


def _startup_bytes(kind):
    return encode_startup2(wire.startup(kind))


def _record(step):
    EngineeringSession.order.append(step)


class EngineeringRuntime:
    """Native runtime stand-in: logs its preflight and close, and can fail the drain on request."""

    async def preflight(self, *, managed_policy):
        _record('guarded_preflight')
        if managed_policy != 'absent':
            raise AssertionError('unadmitted policy')
        return {'observed': 'engineering-runtime'}

    async def aclose(self):
        _record('runtime_close')
        if EngineeringSession.close_failure:
            raise OSError('unproven runtime drain')


class EngineeringSession:
    """Private endpoint stand-in. Class attributes are shared state every test resets."""

    order = []
    instances = []
    close_failure = False
    wrong_ack = False
    # Only startup3 sessions carry a qualification run; startup2 never does.
    _qualification = None

    def __init__(self, packet, *, namespace):
        self._packet = copy.deepcopy(packet)
        self._namespace = namespace
        self.runtime = EngineeringRuntime()
        self._adopted = False
        self.closed = False
        self.events = []
        self.__class__.instances.append(self)

    async def adopt(self):
        self.order.append('adopt')
        self._adopted = True

    async def send(self, event):
        self.order.append(event['type'])
        self.events.append(copy.deepcopy(event))

    async def receive(self):
        self.order.append('accounting_ack')
        receipt = self._packet['request']['receipt']
        fields = ACK_FIELDS['trial' if self._namespace == 'trial' else 'operation']
        echoed = {field: receipt[field] for field in fields}
        if self.wrong_ack:
            # A boolean where an integer belongs: right value under ==, wrong type.
            echoed['attempt'] = True
        return {'type': 'engine_start_ack', **echoed}

    async def aclose(self):
        self.order.append('session_close')
        self.closed = True


class EngineeringAdapter:
    """Trial adapter stand-in exposing only the guarded admission path."""

    admitted = True

    def __init__(self, pin):
        pass

    def admit_preflight(self):
        _record('static_admission')
        return {'admitted': self.admitted, 'runtime': {'managed_policy': 'absent'}}

    def verify_observed(self, runtime):
        _record('verified_observation')
        return {'supported': True, 'capability_hash': 'c' * 64, 'runtime': runtime}

    def verify(self):
        raise AssertionError('legacy unguarded verifier bypassed native route')


def _reset_engineering_state():
    EngineeringSession.order = []
    EngineeringSession.instances = []
    EngineeringSession.close_failure = False
    EngineeringSession.wrong_ack = False
    EngineeringAdapter.admitted = True


class StartupRoutesTests(unittest.TestCase):
    def setUp(self):
        _reset_engineering_state()

    def _startup2_route(self):
        self.assertTrue(
            callable(getattr(native, 'run_startup2', None)), 'actual startup2 worker route missing'
        )
        return native.run_startup2

    def _run_preflight(self, route):
        return asyncio.run(route(_startup_bytes('preflight'), entrypoint='trial'))

    def _engineering_patches(self):
        return (
            patch.object(native, 'NativeWorkerSessionV2', EngineeringSession),
            patch.object(claude, 'ClaudeTrialAdapter', EngineeringAdapter),
        )

    def test_fixed_mains_pass_original_bytes_and_namespace_to_new_route(self):
        mains = (
            (trial_worker, 'trial'),
            (trial_worker, 'preflight'),
            (operation_worker, 'operation'),
        )
        for module, kind in mains:
            raw = _startup_bytes(kind)
            route = AsyncMock(return_value=0)
            expected_entrypoint = 'operation' if module is operation_worker else 'trial'
            legacy_route = AsyncMock(side_effect=AssertionError('legacy route used'))
            with (
                self.subTest(kind=kind),
                patch.object(native, 'run_startup2', route, create=True),
                patch.object(module, 'run_request', legacy_route),
                patch.object(module.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(raw))),
                patch.object(module.sys, 'stdout', SimpleNamespace(buffer=io.BytesIO())),
            ):
                self.assertEqual(module.main(), 0)
                route.assert_awaited_once_with(raw, entrypoint=expected_entrypoint)

    def test_noncanonical_duplicate_and_cross_namespace_rejected_before_endpoint_adoption(self):
        route = self._startup2_route()
        preflight = _startup_bytes('preflight')
        duplicated_key = preflight.replace(b'"version":2', b'"version":2,"version":2', 1)
        rejected = (
            (duplicated_key, 'trial'),
            (preflight, 'operation'),
            (_startup_bytes('operation'), 'trial'),
        )
        with patch.object(native, 'NativeWorkerSessionV2', EngineeringSession):
            for raw, entrypoint in rejected:
                with self.subTest(entrypoint=entrypoint), self.assertRaises(ValueError):
                    asyncio.run(route(raw, entrypoint=entrypoint))
        self.assertEqual(EngineeringSession.instances, [])

    def test_preflight_adopts_then_admits_then_verifies_and_closes_before_success(self):
        route = self._startup2_route()
        session_patch, adapter_patch = self._engineering_patches()
        with session_patch, adapter_patch:
            self.assertEqual(self._run_preflight(route), 0)
        self.assertEqual(EngineeringSession.order, SUCCESSFUL_PREFLIGHT_ORDER)
        self.assertEqual(
            EngineeringSession.instances[0].events[0]['runtime'],
            {'observed': 'engineering-runtime'},
        )

    def test_unqualified_static_admission_prevents_every_cli_and_always_closes(self):
        route = self._startup2_route()
        EngineeringAdapter.admitted = False
        session_patch, adapter_patch = self._engineering_patches()
        with session_patch, adapter_patch:
            with self.assertRaises(ValueError):
                self._run_preflight(route)
        self.assertNotIn('guarded_preflight', EngineeringSession.order)
        self.assertNotIn('preflight_complete', EngineeringSession.order)
        self.assertTrue(EngineeringSession.instances[0].closed)

    def test_runtime_close_failure_never_emits_preflight_complete(self):
        route = self._startup2_route()
        EngineeringSession.close_failure = True
        session_patch, adapter_patch = self._engineering_patches()
        with session_patch, adapter_patch:
            with self.assertRaises(OSError):
                self._run_preflight(route)
        self.assertNotIn('preflight_complete', EngineeringSession.order)
        self.assertTrue(EngineeringSession.instances[0].closed)

    def test_trial_and_operation_delegation_keeps_adopted_private_endpoint_owner(self):
        route = self._startup2_route()
        for kind, module in (('trial', trial_worker), ('operation', operation_worker)):
            delegate = AsyncMock()
            with (
                self.subTest(kind=kind),
                patch.object(native, 'NativeWorkerSessionV2', EngineeringSession),
                patch.object(module, 'run_request', delegate),
            ):
                asyncio.run(route(_startup_bytes(kind), entrypoint=kind))
                session = EngineeringSession.instances[-1]
                delegate.assert_awaited_once_with(
                    session._packet['request'],
                    session.receive,
                    session.send,
                    native_session=session,
                )
                self.assertTrue(session.closed)


class NativeTrialLookupTests(unittest.TestCase):
    setUp = StartupRoutesTests.setUp
    kind, module = 'trial', trial_worker

    def _build_payload(self):
        harness = profile_fixture.TrialProfileFourTests()
        profile, _engine, _listing, receipt = harness.installation()
        self.addCleanup(harness.doCleanups)
        return {
            'version': 1,
            'config_pin': profile.pin,
            'workspace_root': str(Path(receipt['path']).parents[1]),
            'receipt': receipt,
            'capability_hash': 'c' * 64,
        }

    def _expected_tools(self):
        tools = ['mcp__fixture__fixture_read']
        if self.kind == 'trial':
            tools.append('mcp__skill__skill_asset_read')
        return tools

    def _run_through_native_session(self):
        payload = self._build_payload()
        packet = wire.startup(self.kind)
        packet['request'] = payload
        session = EngineeringSession(packet, namespace=self.kind)
        case = self

        class RecordingEngine:
            def __init__(self, **kwargs):
                self.cwd = kwargs['cwd']
                self.session_id = None
                self._on_stderr = lambda _: None

            async def query(self, prompt):
                options = self.trial_profile.options(self)
                case.assertEqual(options.allowed_tools, case._expected_tools())
                case.assertTrue(callable(getattr(self.trial_profile, 'create_client', None)))
                await self.trial_profile.before_query()
                _record('user_query')
                yield dict(EXACT_ARTIFACT)

        async def adopt_and_run():
            await session.adopt()
            # The worker must talk through the adopted session, never these legacy pipes.
            await self.module.run_request(
                payload,
                AsyncMock(side_effect=AssertionError('foreign ACK')),
                AsyncMock(side_effect=AssertionError('foreign emit')),
                engine_factory=RecordingEngine,
                native_session=session,
            )

        with (
            patch.object(native, 'NativeWorkerSessionV2', EngineeringSession),
            patch.object(claude, 'ClaudeTrialAdapter', EngineeringAdapter),
            patch(
                'improvement_native_profile.NativeProfileBinding',
                profile_fixture.EngineeringBinding,
            ),
            patch.object(
                trial_worker,
                '_sdk_hidden_processes',
                side_effect=AssertionError('legacy process shim'),
            ),
        ):
            asyncio.run(adopt_and_run())
        return session

    def test_actual_request_uses_native_binding_private_ack_and_runtime_close_before_completion(
        self,
    ):
        session = self._run_through_native_session()
        steps = EngineeringSession.order
        must_precede = (
            ('static_admission', 'guarded_preflight'),
            ('verified_observation', 'worker_ready'),
            ('accounting_ack', 'user_query'),
            ('runtime_close', 'worker_complete'),
        )
        for earlier, later in must_precede:
            self.assertLess(steps.index(earlier), steps.index(later))
        self.assertEqual(session.events[-2]['event'], EXACT_ARTIFACT)

    def test_wrong_typed_private_ack_never_queries_or_completes(self):
        EngineeringSession.wrong_ack = True
        with self.assertRaises(ValueError):
            self._run_through_native_session()
        self.assertNotIn('user_query', EngineeringSession.order)
        self.assertNotIn('worker_complete', EngineeringSession.order)

    def test_runtime_drain_failure_after_engine_never_completes(self):
        EngineeringSession.close_failure = True
        with self.assertRaises(OSError):
            self._run_through_native_session()
        self.assertIn('user_query', EngineeringSession.order)
        self.assertNotIn('worker_complete', EngineeringSession.order)

    def test_new_input_cannot_enter_legacy_worker_or_unguarded_verifier(self):
        payload = self._build_payload()
        with self.assertRaisesRegex(ValueError, 'native_worker_required'):
            asyncio.run(
                self.module.run_request(
                    payload,
                    AsyncMock(),
                    AsyncMock(),
                    adapter_factory=EngineeringAdapter,
                    engine_factory=lambda **kwargs: self.fail('legacy engine constructed'),
                )
            )
        self.assertNotIn('guarded_preflight', EngineeringSession.order)


class NativeActionLookupTests(NativeTrialLookupTests):
    kind, module = 'operation', operation_worker

    def _build_payload(self):
        harness = operation_fixture.OperationProfileTwoTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        profile, _, _, receipt = harness.installation()
        return {
            'version': 1,
            'config_pin': profile.config,
            'workspace_root': str(profile.workspace.root),
            'receipt': receipt,
            'capability_hash': 'c' * 64,
        }


if __name__ == '__main__':
    unittest.main()
