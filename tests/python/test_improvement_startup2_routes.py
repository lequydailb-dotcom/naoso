"""Routing of startup2 packets into the native worker, and the order its steps run in.

Only the worker modules are real here. The session, runtime and adapter below merely record
what they were asked to do, so no native engine is ever launched. The baseline5 route tests
borrow `EngineeringSession`, `EngineeringAdapter`, `StartupRoutesTests.setUp`, `wire` and
`native` from this module, which is why those names must not change.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import contextlib
import copy
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import improvement_claude as claude
import improvement_native_worker as native
import improvement_operation_worker as operation_worker
import improvement_worker as trial_worker
from improvement_native_protocol import encode_startup2
from improvement_store import _json
import test_improvement_native_protocol as wire
import test_improvement_operation_profile2 as operation_fixture
import test_improvement_trial_profile4 as profile_fixture

# Which receipt fields the private ACK has to repeat, by namespace.
ACK_FIELDS = {
    'trial': ('trial_id', 'attempt', 'input_hash'),
    'operation': ('operation_id', 'attempt', 'role', 'purpose', 'input_hash'),
}
PREFLIGHT_STEPS = (
    'adopt',
    'static_admission',
    'guarded_preflight',
    'verified_observation',
    'runtime_close',
    'preflight_complete',
    'session_close',
)
WORKERS = {'trial': trial_worker, 'operation': operation_worker}
OBSERVED_RUNTIME = {'observed': 'engineering-runtime'}
EXACT_ARTIFACT = {'type': 'artifact', 'content': 'Exact output\r\n'}
FIXTURE_TOOL = 'mcp__fixture__fixture_read'


def packet_bytes(kind):
    return encode_startup2(wire.startup(kind))


def note(step):
    EngineeringSession.order.append(step)


def recorded_steps():
    return EngineeringSession.order


def first_session():
    return EngineeringSession.instances[0]


def arm(**flags):
    """Turn on failure switches of the fake session, such as close_failure or wrong_ack."""
    for flag, value in flags.items():
        setattr(EngineeringSession, flag, value)


class EngineeringRuntime:
    """Fake native runtime. It logs preflight and close; close fails when the test says so."""

    async def preflight(self, *, managed_policy):
        note('guarded_preflight')
        if managed_policy != 'absent':
            raise AssertionError('unadmitted policy')
        return dict(OBSERVED_RUNTIME)

    async def aclose(self):
        note('runtime_close')
        if EngineeringSession.close_failure:
            raise OSError('runtime drain could not be proven')


class EngineeringSession:
    """Fake private endpoint. The class attributes are shared and reset before every test."""

    order = []
    instances = []
    close_failure = False
    wrong_ack = False
    # A qualification run belongs to startup3 only, so it stays empty for startup2.
    _qualification = None

    def __init__(self, packet, *, namespace):
        type(self).instances.append(self)
        self.events = []
        self.closed = False
        self._adopted = False
        self._namespace = namespace
        self._packet = copy.deepcopy(packet)
        self.runtime = EngineeringRuntime()

    async def adopt(self):
        self._adopted = True
        note('adopt')

    async def send(self, event):
        self.events.append(copy.deepcopy(event))
        note(event['type'])

    async def receive(self):
        note('accounting_ack')
        request = self._packet['request']
        namespace = 'trial' if self._namespace == 'trial' else 'operation'
        ack = {'type': 'engine_start_ack'}
        ack.update((name, request['receipt'][name]) for name in ACK_FIELDS[namespace])
        if self.wrong_ack:
            # True compares equal to 1, but it is a bool where an int is required.
            ack['attempt'] = True
        return ack

    async def aclose(self):
        self.closed = True
        note('session_close')


class EngineeringAdapter:
    """Fake trial adapter that only offers the guarded admission path."""

    admitted = True

    def __init__(self, pin):
        pass

    def admit_preflight(self):
        note('static_admission')
        return dict(admitted=self.admitted, runtime=dict(managed_policy='absent'))

    def verify_observed(self, runtime):
        note('verified_observation')
        return dict(supported=True, capability_hash='c' * 64, runtime=runtime)

    def verify(self):
        raise AssertionError('legacy unguarded verifier bypassed native route')


def reset_recorders():
    EngineeringSession.order = []
    EngineeringSession.instances = []
    arm(close_failure=False, wrong_ack=False)
    EngineeringAdapter.admitted = True


@contextlib.contextmanager
def engineering_seams(adapter=True):
    """Swap in the fake session and, unless told otherwise, the fake adapter."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(native, 'NativeWorkerSessionV2', EngineeringSession))
        if adapter:
            stack.enter_context(patch.object(claude, 'ClaudeTrialAdapter', EngineeringAdapter))
        yield


class StartupRoutesTests(unittest.TestCase):
    def setUp(self):
        reset_recorders()

    def route(self):
        handler = getattr(native, 'run_startup2', None)
        self.assertTrue(callable(handler), 'actual startup2 worker route missing')
        return handler

    def run_preflight(self):
        handler = self.route()
        return asyncio.run(handler(packet_bytes('preflight'), entrypoint='trial'))

    def test_each_main_hands_the_raw_packet_to_the_new_route(self):
        for module, kind, entrypoint in (
            (trial_worker, 'trial', 'trial'),
            (trial_worker, 'preflight', 'trial'),
            (operation_worker, 'operation', 'operation'),
        ):
            raw = packet_bytes(kind)
            new_route = AsyncMock(return_value=0)
            fake_stdin = SimpleNamespace(buffer=io.BytesIO(raw))
            fake_stdout = SimpleNamespace(buffer=io.BytesIO())
            with (
                self.subTest(kind=kind),
                patch.object(native, 'run_startup2', new_route, create=True),
                patch.object(
                    module,
                    'run_request',
                    AsyncMock(side_effect=AssertionError('legacy route used')),
                ),
                patch.object(module.sys, 'stdin', fake_stdin),
                patch.object(module.sys, 'stdout', fake_stdout),
            ):
                exit_code = module.main()
                self.assertEqual(exit_code, 0)
                new_route.assert_awaited_once_with(raw, entrypoint=entrypoint)

    def test_malformed_or_misrouted_packets_fail_before_any_session_exists(self):
        handler = self.route()
        preflight = packet_bytes('preflight')
        repeated_key = preflight.replace(b'"version":2', b'"version":2,"version":2', 1)
        with engineering_seams(adapter=False):
            for raw, entrypoint in (
                (repeated_key, 'trial'),
                (preflight, 'operation'),
                (packet_bytes('operation'), 'trial'),
            ):
                with self.subTest(entrypoint=entrypoint):
                    attempt = handler(raw, entrypoint=entrypoint)
                    self.assertRaises(ValueError, asyncio.run, attempt)
        self.assertEqual(EngineeringSession.instances, [])

    def test_successful_preflight_runs_every_step_in_order(self):
        with engineering_seams():
            self.assertEqual(self.run_preflight(), 0)
        self.assertEqual(recorded_steps(), list(PREFLIGHT_STEPS))
        self.assertEqual(first_session().events[0]['runtime'], OBSERVED_RUNTIME)

    def test_refused_admission_skips_the_cli_yet_still_closes(self):
        EngineeringAdapter.admitted = False
        with engineering_seams(), self.assertRaises(ValueError):
            self.run_preflight()
        for step in ('guarded_preflight', 'preflight_complete'):
            self.assertNotIn(step, recorded_steps())
        self.assertTrue(first_session().closed)

    def test_failed_runtime_close_means_no_preflight_complete(self):
        arm(close_failure=True)
        with engineering_seams(), self.assertRaises(OSError):
            self.run_preflight()
        self.assertNotIn('preflight_complete', recorded_steps())
        self.assertTrue(first_session().closed)

    def test_delegated_request_keeps_the_adopted_session_as_owner(self):
        handler = self.route()
        for kind, worker_module in WORKERS.items():
            delegate = AsyncMock()
            with (
                self.subTest(kind=kind),
                engineering_seams(adapter=False),
                patch.object(worker_module, 'run_request', delegate),
            ):
                asyncio.run(handler(packet_bytes(kind), entrypoint=kind))
                owner = EngineeringSession.instances[-1]
                delegate.assert_awaited_once_with(
                    owner._packet['request'], owner.receive, owner.send, native_session=owner
                )
                self.assertTrue(owner.closed, f'{kind} session left open')


class NativeTrialLookupTests(unittest.TestCase):
    kind = 'trial'
    module = trial_worker
    expected_tools = [FIXTURE_TOOL, 'mcp__skill__skill_asset_read']

    def setUp(self):
        reset_recorders()

    def request_payload(self):
        donor = profile_fixture.TrialProfileFourTests()
        profile, _engine, _listing, receipt = donor.installation()
        self.addCleanup(donor.doCleanups)
        return dict(
            version=1,
            config_pin=profile.pin,
            workspace_root=str(Path(receipt['path']).parents[1]),
            receipt=receipt,
            capability_hash='c' * 64,
        )

    def run_inside_native_session(self):
        payload = self.request_payload()
        packet = dict(wire.startup(self.kind), request=payload)
        adopted = EngineeringSession(packet, namespace=self.kind)
        test = self

        class RecordingEngine:
            def __init__(self, *, cwd, **_options):
                self.session_id = None
                self.cwd = cwd
                self._on_stderr = lambda _line: None

            async def query(self, prompt):
                profile = self.trial_profile
                test.assertEqual(profile.options(self).allowed_tools, test.expected_tools)
                test.assertTrue(callable(getattr(profile, 'create_client', None)))
                await profile.before_query()
                note('user_query')
                yield dict(EXACT_ARTIFACT)

        def forbidden(label):
            return AsyncMock(side_effect=AssertionError(label))

        async def adopt_then_run():
            await adopted.adopt()
            # Everything must flow through the adopted session; the legacy pipes must stay idle.
            await self.module.run_request(
                payload,
                forbidden('foreign ACK'),
                forbidden('foreign emit'),
                engine_factory=RecordingEngine,
                native_session=adopted,
            )

        binding = patch(
            'improvement_native_profile.NativeProfileBinding', profile_fixture.EngineeringBinding
        )
        no_shim = patch.object(
            trial_worker, '_sdk_hidden_processes', side_effect=AssertionError('legacy process shim')
        )
        with engineering_seams(), binding, no_shim:
            asyncio.run(adopt_then_run())
        return adopted

    def test_native_binding_ack_and_runtime_close_come_before_completion(self):
        finished = self.run_inside_native_session()
        position = recorded_steps().index
        for earlier, later in (
            ('static_admission', 'guarded_preflight'),
            ('verified_observation', 'worker_ready'),
            ('accounting_ack', 'user_query'),
            ('runtime_close', 'worker_complete'),
        ):
            self.assertLess(position(earlier), position(later))
        self.assertEqual(finished.events[-2]['event'], EXACT_ARTIFACT)

    def test_badly_typed_ack_stops_before_the_query(self):
        arm(wrong_ack=True)
        self.assertRaises(ValueError, self.run_inside_native_session)
        for step in ('user_query', 'worker_complete'):
            self.assertNotIn(step, recorded_steps())

    def test_failed_drain_after_the_engine_ran_never_completes(self):
        arm(close_failure=True)
        self.assertRaises(OSError, self.run_inside_native_session)
        self.assertIn('user_query', recorded_steps())
        self.assertNotIn('worker_complete', recorded_steps())

    def test_legacy_entry_without_native_session_is_refused(self):
        legacy_call = self.module.run_request(
            self.request_payload(),
            AsyncMock(),
            AsyncMock(),
            adapter_factory=EngineeringAdapter,
            engine_factory=lambda **kwargs: self.fail('legacy engine constructed'),
        )
        self.assertRaisesRegex(ValueError, 'native_worker_required', asyncio.run, legacy_call)
        self.assertNotIn('guarded_preflight', recorded_steps())


class NativeActionLookupTests(NativeTrialLookupTests):
    kind = 'operation'
    module = operation_worker
    expected_tools = [FIXTURE_TOOL]

    def request_payload(self):
        donor = operation_fixture.OperationProfileTwoTests()
        donor.setUp()
        self.addCleanup(donor.doCleanups)
        profile, _engine, _listing, receipt = donor.installation()
        return dict(
            version=1,
            config_pin=profile.config,
            workspace_root=str(profile.workspace.root),
            receipt=receipt,
            capability_hash='c' * 64,
        )


if __name__ == '__main__':
    unittest.main()
