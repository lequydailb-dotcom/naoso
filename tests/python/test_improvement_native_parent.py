"""The real M0 parent boundary, exercised through stand-in guardian and release seams.

No native child is ever spawned. test_improvement_baseline5_routes copies five members of
NativeParentTests onto its own class (setUp, current, boundary, launch and records), so those
members may rely only on attributes set by setUp and on the module-level helpers below, never
on other methods of this class.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import importlib
import importlib.util
import json
import subprocess
import sys
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import test_improvement_native_decision_store as fixture
import test_improvement_native_sdk as sdk_fixture
import improvement_store as IM
from improvement_native_protocol import _canonical

OBSERVED_RUNTIME = {'engineering': 'actual observation seam'}
# Image packet fields that the observation hash leaves out.
UNHASHED_IMAGE_FIELDS = ('version', 'type', 'sequence', 'observation_hash')
NO_WINDOW_FLAGS = 0x08000006
TRIAL_REQUEST_KEYS = ('trial_id', 'attempt')
OPERATION_REQUEST_KEYS = ('operation_id', 'attempt', 'role', 'purpose')
LAUNCH_FIELDS = ('launch_nonce', 'worker_pid', 'worker_birth')
ALLOWED_POLICY = {'mode': 'suggest', 'version': 0}
SUPPORTED = {'supported': True, 'capability_hash': 'c' * 64}
NARROW_SCOPE = '9' * 64
REQUEST_CAPABILITY = 'd' * 64


def sha256_json(material):
    text = json.dumps(material, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def preflight_argv(pin, purpose):
    """Command line of the two preflight probes: --version, otherwise auth status."""
    cli = pin['cli_path']
    return [cli, '--version'] if purpose == 'adapter_version' else [cli, 'auth', 'status', '--json']


def preflight_join(pin, policy, options, invocation, environment):
    """Build a joined image decision for one preflight probe that agrees with the pin."""
    purpose = invocation['purpose']
    decision = fixture.joined()
    observed = decision['image']
    shared_values = {
        'launch_nonce': options['launch_nonce'],
        'purpose': purpose,
        'nonce': invocation['nonce'],
    }
    decision.update(shared_values)
    observed.update(shared_values)
    for side in ('actual', 'selected'):
        observed['comparison'][side]['sha256'] = pin['cli_hash']
    covered = {k: v for k, v in observed.items() if k not in UNHASHED_IMAGE_FIELDS}
    observed['observation_hash'] = sha256_json(covered)
    decision['observation_hash'] = observed['observation_hash']

    command = preflight_argv(pin, purpose)
    consistency = {
        'version': 1,
        'argv_hash': IM._hash(command),
        'command_line_hash': sha256_text(subprocess.list2cmdline(command)),
        'cwd_hash': sha256_text(policy['scratch']),
        'creationflags': NO_WINDOW_FLAGS,
    }
    decision['dispatch'] = {
        'version': 1,
        'purpose': purpose,
        'basis': 'native_argument_consistency',
        'environment_hash': IM._hash(environment),
        'source_policy_hash': pin['profile_hash'],
        'argument_consistency': consistency,
    }
    decision['dispatch_hash'] = IM._hash(decision['dispatch'])
    return decision


def query_environment(environment, pin, receipt):
    """What the SDK query child actually receives: the worker environment plus SDK markers."""
    seen_by_child = dict(environment)
    seen_by_child['CLAUDE_CODE_ENTRYPOINT'] = 'sdk-py'
    seen_by_child['CLAUDE_AGENT_SDK_VERSION'] = pin['sdk_version']
    seen_by_child['PWD'] = receipt['path']
    return seen_by_child


def _retarget_image(packet, body):
    """Recompute an image body's hash over the launch identity plus the body itself."""
    covered = {field: packet[field] for field in LAUNCH_FIELDS}
    for field, value in body.items():
        if field not in ('type', 'observation_hash'):
            covered[field] = value
    body['observation_hash'] = sha256_json(covered)


def _retarget_dispatch(body, options, receipt, pin):
    """Point a dispatch body at the environment this launch really hands the child."""
    seen_environment = options['environment']
    if body['purpose'] == 'query':
        seen_environment = query_environment(seen_environment, pin, receipt)
    body['dispatch']['environment_hash'] = IM._hash(seen_environment)
    body['dispatch_hash'] = IM._hash(body['dispatch'])


def align_trace_with_launch(packets, options, receipt, pin):
    """Patch a canned trace in place so its nonces and hashes belong to this launch."""
    planned = options['invocations']
    nonce_of = {entry['purpose']: entry['nonce'] for entry in planned}
    for packet in packets:
        packet['launch_nonce'] = options['launch_nonce']
        body = packet['body']
        if body['type'] == 'launch_offer':
            body['images'] = copy.deepcopy(planned)
        elif body['type'] == 'dispatch_observed':
            body['nonce'] = nonce_of[body['purpose']]
            _retarget_dispatch(body, options, receipt, pin)
        elif body['type'] == 'image_observed':
            body['nonce'] = nonce_of[body['purpose']]
            _retarget_image(packet, body)


class StubAdapter:
    """Adapter stand-in: admission follows harness.admitted, verification checks the order."""

    def __init__(self, harness):
        self.harness = harness

    def admit_preflight(self):
        harness = self.harness
        harness.calls.append('admission')
        if harness.admitted:
            return {'admitted': True, 'reason': None}
        return {'admitted': False, 'reason': 'unqualified'}

    def verify_observed(self, value):
        harness = self.harness
        harness.calls.append('verified')
        # Verifying is only legal once the guardian it came from has shut.
        harness.assertTrue(harness.owners[-1].closed)
        harness.assertEqual(value, OBSERVED_RUNTIME)
        return dict(SUPPORTED)


class StubGuardian:
    """Guardian stand-in that replays the preflight joins through the real persistence.

    The boundary builds it itself, so the owning test case arrives as a class attribute
    on a per-test subclass (see guardian_for).
    """

    harness = None

    def __init__(self, guardian_manifest, policy, **options):
        harness = self.harness
        self.policy = policy
        self.options = options
        self.closed = False
        self._worker_exit_code = harness.worker_exit
        self._guardian_exit_code = harness.guardian_exit
        harness.owners.append(self)

    async def start(self, startup):
        harness = self.harness
        harness.calls.append('start')
        self.startup = copy.deepcopy(startup)
        harness.assertEqual(startup['kind'], 'preflight')
        expected_request = {'version': 1, 'config_pin': harness.pin}
        harness.assertEqual(startup['request'], expected_request)
        store_then_allow = self.options['persist_before_allow']
        child_environment = startup['environment']
        for probe in self.options['invocations']:
            decision = preflight_join(
                harness.pin, self.policy, self.options, probe, child_environment
            )
            if harness.mutator is not None:
                harness.mutator(decision)
            outcome = await store_then_allow(decision)
            harness.assertEqual(outcome['decision'], 'allow')

    async def receive(self):
        harness = self.harness
        harness.receiving.set()
        if harness.block_receive:
            # Never returns, so the caller can be cancelled while waiting here.
            await asyncio.Event().wait()
        finished = {'type': 'preflight_complete', 'runtime': dict(OBSERVED_RUNTIME)}
        return {'version': 2, 'sequence': 1, 'body': finished}

    @property
    def closing_observations(self):
        drain_packet = {
            'version': 2,
            'sequence': 2,
            'body': {'type': 'drained', 'engineering': True},
        }
        return (drain_packet,)

    async def aclose(self):
        harness = self.harness
        harness.closing.set()
        await harness.release_close.wait()
        harness.calls.append('closed')
        self.closed = True


def guardian_for(harness):
    return type('BoundGuardian', (StubGuardian,), {'harness': harness})


def release_answer(pin, scratch):
    """What a qualified release launch hands back to the parent boundary."""
    return {
        'guardian_manifest': {'engineering': True},
        'policy': {'scratch': str(scratch)},
        'image_policy': dict(version=1, path=pin['cli_path'], sha256=pin['cli_hash']),
        'release_fingerprint': 'd' * 64,
        'qualification_hash': 'e' * 64,
    }


class NativeParentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture.fixture.ImprovementStoreTests.setUp(self)
        IM.ensure(self.rs)
        parent_name = 'improvement_native_parent'
        self.assertIsNotNone(
            importlib.util.find_spec(parent_name), 'actual parent native boundary missing'
        )
        self.m = importlib.import_module(parent_name)
        self.pin = sdk_fixture.pin()
        self.scope = NARROW_SCOPE

        # Knobs a test may flip before running, and the trail the stand-ins leave.
        self.admitted = True
        self.mutator = None
        self.block_receive = False
        self.worker_exit = 0
        self.guardian_exit = 0
        self.calls = []
        self.owners = []
        self.receiving = asyncio.Event()
        self.closing = asyncio.Event()
        self.release_close = asyncio.Event()
        self.release_close.set()

        self.adapter = StubAdapter(self)
        self.guardian = guardian_for(self)

    def current(self, connection, joined):
        self.calls.append('current')
        policy_now = self.store._policy(connection, 'brain-a')
        if policy_now != ALLOWED_POLICY:
            raise IM.ConflictError('current_policy_changed')
        return 'allow'

    def boundary(self):
        return self.m.NativeParentBoundary(
            self.pin, self.store, self.owner, scope_hash=self.scope, current=self.current
        )

    def launch(self, pin, *, kind, scratch):
        self.calls.append('release')
        self.assertEqual(pin, self.pin)
        return release_answer(self.pin, scratch)

    def records(self):
        with closing(self.rs._conn()) as connection:
            cursor = connection.execute('SELECT * FROM improvement_events')
            return list(map(dict, cursor))

    async def run_preflight(self):
        with (
            patch.object(self.m, 'GuardianSessionV2', self.guardian),
            patch.object(self.m, 'qualified_launch', side_effect=self.launch),
        ):
            return await self.boundary().verify(self.adapter)

    def rows_for(self, operation):
        return [entry for entry in self.records() if entry['operation'] == operation]

    def assert_closed_without_verifying(self):
        first_guardian = self.owners[0]
        self.assertTrue(first_guardian.closed)
        self.assertNotIn('verified', self.calls)

    async def test_refused_admission_stops_before_release_and_guardian(self):
        self.admitted = False
        outcome = await self.run_preflight()
        self.assertFalse(outcome['supported'])
        self.assertEqual(self.calls, ['admission'])
        self.assertEqual(self.owners, [])
        self.assertEqual(self.records(), [])

    async def test_preflight_stores_two_decisions_one_evidence_and_closes_before_verify(self):
        outcome = await self.run_preflight()
        self.assertTrue(outcome['supported'])
        opening, ending = self.calls[:4], self.calls[-2:]
        self.assertEqual(opening, ['admission', 'release', 'current', 'start'])
        self.assertEqual(ending, ['closed', 'verified'])
        self.assertEqual(len(self.rows_for('native_image_decision')), 2)
        self.assertEqual(len(self.rows_for('native_preflight_evidence')), 1)
        self.assertTrue(self.owners[0].closed)

    async def test_worker_exit_7_after_completion_fails_but_keeps_the_closing_trace(self):
        self.worker_exit = 7
        with self.assertRaisesRegex(RuntimeError, 'native_preflight_exit_failed'):
            await self.run_preflight()
        self.assert_closed_without_verifying()

        evidence = self.rows_for('native_preflight_evidence')[0]
        digests = json.loads(evidence['result_json'])['blob_hashes']
        # Glued back together, the encrypted blobs are the trace with its closing packet.
        trace_bytes = b''.join(self.blobs.read('brain-a', digest) for digest in digests)
        body_types = [packet['body']['type'] for packet in json.loads(trace_bytes)]
        self.assertEqual(body_types, ['preflight_complete', 'drained'])

    async def test_environment_drift_in_a_dispatch_is_never_allowed(self):
        def spoil_environment_hash(decision):
            decision['dispatch']['environment_hash'] = '0' * 64
            decision['dispatch_hash'] = IM._hash(decision['dispatch'])

        self.mutator = spoil_environment_hash
        with self.assertRaisesRegex(ValueError, 'native_parent_dispatch_drift'):
            await self.run_preflight()
        self.assert_closed_without_verifying()
        stored_operations = [entry['operation'] for entry in self.records()]
        self.assertEqual(stored_operations, ['native_preflight_evidence'])

    async def test_revoked_policy_stops_before_the_guardian_starts(self):
        self.store.set_policy(
            self.owner, 'off', expected_version=0, event_key='policy-revoked-before-native'
        )
        with self.assertRaisesRegex(IM.ConflictError, 'current_policy_changed'):
            await self.run_preflight()
        self.assertEqual(self.owners, [])
        self.assertNotIn('start', self.calls)

    async def test_cancelling_twice_still_finishes_close_and_stores_evidence(self):
        self.block_receive = True
        self.release_close.clear()
        running = asyncio.create_task(self.run_preflight())
        try:
            await asyncio.wait_for(self.receiving.wait(), 3)
            running.cancel()
            await asyncio.wait_for(self.closing.wait(), 3)
            # Cancelling again during the close must not cut that close short.
            running.cancel()
            await asyncio.sleep(0)
            self.assertFalse(running.done())
        finally:
            self.release_close.set()
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assert_closed_without_verifying()
        self.assertEqual(len(self.rows_for('native_preflight_evidence')), 1)

    async def test_query_stores_all_four_images_under_full_attempt_scope_and_calls_back(self):
        import test_improvement_native_trace_checks as captures
        from improvement_native_decisions import NativeImageDecisionStore
        from improvement_native_decisions import attempt_scope
        from improvement_sandbox import worker_environment

        pin = self.pin
        stored_decisions = []
        closing_seen = []
        workspace = dict(
            trial_id='genuine-trial', attempt=1, input_hash='c' * 64, path=str(self.root)
        )
        request = dict(deadline_at=time.time() + 60, capability_hash=REQUEST_CAPABILITY)

        async def before_start():
            pass

        async def collect_closing(packets):
            closing_seen.extend(packets)

        async def scripted_worker(kind, given_request, receipt, **options):
            self.assertEqual(given_request, request)
            self.assertEqual(options['environment'], worker_environment(self.root))
            self.assertIs(options['before_engine_start'], before_start)
            purposes = [entry['purpose'] for entry in options['invocations']]
            self.assertEqual(purposes, list(captures.PURPOSES))

            trace = captures.trace(kind, receipt, pin, system_prompt='system')
            align_trace_with_launch(trace, options, receipt, pin)
            validated = captures.trace_checks.validate_native_trace(
                trace,
                kind=kind,
                receipt=receipt,
                pin=pin,
                capability_hash=REQUEST_CAPABILITY,
                system_prompt='system',
                user_prompt='user',
                data_hash=receipt['input_hash'],
            )
            store_then_allow = options['persist_before_allow']
            for decision in validated['joins']:
                stored_decisions.append(decision)
                outcome = await store_then_allow(decision)
                self.assertEqual(outcome['decision'], 'allow')
            try:
                yield trace[-2]
            finally:
                await options['on_closing_observations']((trace[-1],))

        parent_boundary = self.boundary()
        with (
            patch.object(self.m, 'execute_worker_v2', side_effect=scripted_worker),
            patch.object(self.m, 'qualified_launch', side_effect=self.launch),
        ):
            delivered = [
                item
                async for item in parent_boundary.execute(
                    'trial',
                    request,
                    workspace,
                    adapter=self.adapter,
                    workspace_root=self.root,
                    brain_id='brain-a',
                    before_engine_start=before_start,
                    system_prompt='system',
                    tool_policy='pinned_skill',
                    on_closing_observations=collect_closing,
                )
            ]

        self.assertEqual(delivered[0]['body']['type'], 'worker_complete')
        self.assertEqual(closing_seen[0]['body']['type'], 'drained')
        full_scope = attempt_scope(
            kind='trial',
            brain_id='brain-a',
            receipt=workspace,
            config_pin=self.pin,
            capability_hash=request['capability_hash'],
        )
        self.assertNotEqual(full_scope, self.scope)
        reader = NativeImageDecisionStore(self.store)
        self.assertEqual(len(stored_decisions), 4)
        for decision in stored_decisions:
            # The full attempt scope can read each decision; the narrow preflight one cannot.
            readable = reader.read(self.owner, decision, scope_hash=full_scope)
            self.assertEqual(readable['decision'], 'allow')
            with self.assertRaises(PermissionError):
                reader.read(self.owner, decision, scope_hash=self.scope)


def reviewed_release_key(pin):
    """Registry key of a reviewed release built from the pin, with a dummy policy hash."""
    pinned_fields = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')
    return (sys.platform, *(pin[field] for field in pinned_fields), 'a' * 64)


def build_native_request(receipt, request_keys, config_hash):
    """A version 1 request naming the prepared receipt, valid for one more minute."""
    request = {'version': 1}
    for key in request_keys:
        request[key] = receipt[key]
    request['deadline_at'] = time.time() + 60
    request['engine_config_hash'] = config_hash
    request['capability_hash'] = 'c' * 64
    return request


class NativeAdapterBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture.fixture.ImprovementStoreTests.setUp(self)
        IM.ensure(self.rs)
        self.pin = sdk_fixture.pin()

    async def test_reviewed_release_without_bound_authority_never_uses_legacy_observer(self):
        import improvement_native_qualifications as registrations
        from improvement_claude import ClaudeTrialAdapter

        reviewed_table = {reviewed_release_key(self.pin): 'b' * 64}
        with patch.object(registrations, 'REVIEWED_RELEASES', reviewed_table):
            trial_adapter = ClaudeTrialAdapter(self.pin)
            observer_trap = AssertionError('legacy observer selected')
            with patch.object(trial_adapter, '_verify_with_observer', side_effect=observer_trap):
                verdict = trial_adapter.verify()
        self.assertFalse(verdict['supported'])
        self.assertEqual(verdict['reason'], 'native_host_authority_unbound')

    async def test_trial_and_operation_adapters_preflight_on_the_running_loop_once_bound(self):
        import improvement_native_parent as parent
        from improvement_claude import ClaudeTrialAdapter
        from improvement_operation_adapter import ClaudeOperationAdapter

        constructions = []
        verifications = []
        loop_now = asyncio.get_running_loop()

        class RecordingBoundary:
            def __init__(self, pin, assets, principal, **kwargs):
                constructions.append((pin, assets, principal, kwargs))

            async def verify(self, adapter):
                verifications.append((asyncio.get_running_loop(), adapter.pin))
                return dict(SUPPORTED)

        def allow_everything(connection, value):
            return 'allow'

        one_lock = asyncio.Lock()
        probe_trap = AssertionError('unguarded probe')
        adapters = [ClaudeTrialAdapter(self.pin), ClaudeOperationAdapter(self.pin)]
        for subject in adapters:
            with (
                patch('improvement_claude._runtime_observation', side_effect=probe_trap),
                patch.object(parent, 'NativeParentBoundary', RecordingBoundary),
            ):
                subject.bind_native_authority(
                    self.store,
                    self.owner,
                    scope_hash=NARROW_SCOPE,
                    current=allow_everything,
                    lock=one_lock,
                )
                verdict = await subject.verify_async()
                self.assertTrue(verdict['supported'])
                # Once bound, the blocking verifier refuses to run inside an event loop.
                with self.assertRaisesRegex(RuntimeError, 'native_sync_preflight_in_async_context'):
                    subject.verify()

        self.assertEqual(verifications, [(loop_now, self.pin)] * 2)
        self.assertEqual(len(constructions), 2)
        for _pin, assets, principal, kwargs in constructions:
            self.assertTrue(assets is self.store and principal is self.owner)
            self.assertIs(kwargs['lock'], one_lock)

    async def test_current_inputs_reach_the_parent_and_legacy_inputs_are_refused(self):
        import test_improvement_operation_workspace as workspace_fixture
        import test_improvement_read_outcome_broker as manifest_fixture
        from improvement_claude import ClaudeTrialAdapter
        from improvement_operation_adapter import ClaudeOperationAdapter
        from improvement_operation_profile import operation_system_prompt
        from improvement_sandbox import trial_system_prompt

        workspace_tests = workspace_fixture.OperationWorkspaceTests()
        workspace_tests.setUp()
        self.addCleanup(workspace_tests.doCleanups)
        handed_over = []
        marker_packet = {'version': 2, 'body': {'type': 'engineering_passthrough'}}
        config_hash = IM._hash(self.pin)

        class PassthroughBoundary:
            async def execute(self, kind, request, receipt, **kwargs):
                handed_over.append((kind, request, receipt, kwargs))
                yield marker_packet

        async def before_start():
            raise AssertionError('adapter moved accounting outside host')

        async def ignore_closing(packets):
            pass

        def trial_setup(current):
            manifest = manifest_fixture.manifest(4 if current else 1)
            if not current:
                del manifest['effective_view']
            manifest['engine_config_hash'] = config_hash
            barrier = workspace_tests.barrier
            name = 'new-trial' if current else 'old-trial'
            receipt = barrier.prepare(name, 1, manifest)
            self.addCleanup(barrier.cleanup, name, 1)
            subject = ClaudeTrialAdapter(
                self.pin, workspace_root=barrier.root, before_engine_start=before_start
            )
            subject._native_boundary = PassthroughBoundary()
            return receipt, subject, trial_system_prompt(manifest), 'pinned_skill'

        def operation_setup(current):
            manifest = workspace_fixture.materialization()
            manifest['version'] = 2 if current else 1
            manifest['engine_config_hash'] = config_hash
            workspace = workspace_tests.workspace()
            receipt = workspace.prepare('operation-1', 1 if current else 2, manifest)
            self.addCleanup(workspace.cleanup_proven, 'operation-1', receipt['attempt'], receipt)
            subject = ClaudeOperationAdapter(
                self.pin, workspace=workspace, before_engine_start=before_start
            )
            subject._native._native_boundary = PassthroughBoundary()
            return receipt, subject, operation_system_prompt(manifest), 'fixture_only'

        async def collect(subject, request, receipt):
            stream = subject.execute(request, receipt, on_closing_observations=ignore_closing)
            return [packet async for packet in stream]

        launch_trap = AssertionError('legacy launch')
        scenarios = [
            ('trial', trial_setup, TRIAL_REQUEST_KEYS),
            ('operation', operation_setup, OPERATION_REQUEST_KEYS),
        ]
        for kind, setup, request_keys in scenarios:
            for current in (True, False):
                receipt, subject, wanted_prompt, wanted_policy = setup(current)
                request = build_native_request(receipt, request_keys, config_hash)
                with patch('improvement_native_transport.execute_worker', side_effect=launch_trap):
                    if not current:
                        # An old-format input is refused outright rather than routed the old way.
                        legacy_error = kind + '_native_parent_legacy_input'
                        with self.assertRaisesRegex(ValueError, legacy_error):
                            await collect(subject, request, receipt)
                        continue
                    received = await collect(subject, request, receipt)

                self.assertEqual(received, [marker_packet])
                self.assertIs(received[0], marker_packet)
                seen_kind, seen_request, seen_receipt, seen_options = handed_over[-1]
                self.assertEqual((seen_kind, seen_request, seen_receipt), (kind, request, receipt))
                self.assertEqual(seen_options['system_prompt'], wanted_prompt)
                self.assertEqual(seen_options['tool_policy'], wanted_policy)
                self.assertIs(seen_options['on_closing_observations'], ignore_closing)
                self.assertIs(seen_options['before_engine_start'], before_start)
        self.assertEqual(len(handed_over), 2)


if __name__ == '__main__':
    unittest.main()
