"""The real M0 parent owners, driven through engineering guardian and release seams.

No native child process is ever started. ``NativeParentTests.setUp``, ``current``,
``boundary``, ``launch`` and ``records`` are copied onto another test class, so they only
touch attributes ``setUp`` creates and the module-level helpers below.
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
# Fields of an image packet that are not covered by its observation hash.
UNHASHED_IMAGE_FIELDS = ('version', 'type', 'sequence', 'observation_hash')
NO_WINDOW_FLAGS = 0x08000006
TRIAL_REQUEST_KEYS = ('trial_id', 'attempt')
OPERATION_REQUEST_KEYS = ('operation_id', 'attempt', 'role', 'purpose')


def sha256_json(material):
    text = json.dumps(material, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def preflight_argv(pin, purpose):
    if purpose == 'adapter_version':
        return [pin['cli_path'], '--version']
    return [pin['cli_path'], 'auth', 'status', '--json']


def preflight_join(pin, policy, options, invocation, environment):
    """A joined image decision for one preflight invocation, consistent with ``pin``."""
    joined = fixture.joined()
    image = joined['image']
    purpose = invocation['purpose']
    joined['launch_nonce'] = image['launch_nonce'] = options['launch_nonce']
    joined['purpose'] = image['purpose'] = purpose
    joined['nonce'] = image['nonce'] = invocation['nonce']
    for side in ('actual', 'selected'):
        image['comparison'][side]['sha256'] = pin['cli_hash']
    hashed = {key: value for key, value in image.items() if key not in UNHASHED_IMAGE_FIELDS}
    joined['observation_hash'] = image['observation_hash'] = sha256_json(hashed)

    argv = preflight_argv(pin, purpose)
    joined['dispatch'] = {
        'version': 1,
        'purpose': purpose,
        'basis': 'native_argument_consistency',
        'environment_hash': IM._hash(environment),
        'source_policy_hash': pin['profile_hash'],
        'argument_consistency': {
            'version': 1,
            'argv_hash': IM._hash(argv),
            'command_line_hash': sha256_text(subprocess.list2cmdline(argv)),
            'cwd_hash': sha256_text(policy['scratch']),
            'creationflags': NO_WINDOW_FLAGS,
        },
    }
    joined['dispatch_hash'] = IM._hash(joined['dispatch'])
    return joined


def query_environment(environment, pin, receipt):
    """The environment the SDK query child really sees: the worker's plus SDK markers."""
    return {
        **environment,
        'CLAUDE_CODE_ENTRYPOINT': 'sdk-py',
        'CLAUDE_AGENT_SDK_VERSION': pin['sdk_version'],
        'PWD': receipt['path'],
    }


class NativeParentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture.fixture.ImprovementStoreTests.setUp(self)
        IM.ensure(self.rs)
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_native_parent'),
            'actual parent native boundary missing',
        )
        self.m = importlib.import_module('improvement_native_parent')
        self.pin = sdk_fixture.pin()
        self.scope = '9' * 64

        # Knobs the tests turn, and what the fakes record.
        self.calls = []
        self.owners = []
        self.admitted = True
        self.worker_exit = 0
        self.guardian_exit = 0
        self.mutator = None
        self.block_receive = False
        self.receiving = asyncio.Event()
        self.closing = asyncio.Event()
        self.release_close = asyncio.Event()
        self.release_close.set()
        test = self

        class Adapter:
            def admit_preflight(self):
                test.calls.append('admission')
                return {
                    'admitted': test.admitted,
                    'reason': None if test.admitted else 'unqualified',
                }

            def verify_observed(self, value):
                test.calls.append('verified')
                # Verification happens only once the guardian has closed.
                test.assertTrue(test.owners[-1].closed)
                test.assertEqual(value, OBSERVED_RUNTIME)
                return {'supported': True, 'capability_hash': 'c' * 64}

        self.adapter = Adapter()

        class Guardian:
            def __init__(self, guardian_manifest, policy, **options):
                self.policy = policy
                self.options = options
                self.closed = False
                self._worker_exit_code = test.worker_exit
                self._guardian_exit_code = test.guardian_exit
                test.owners.append(self)

            async def start(self, startup):
                test.calls.append('start')
                self.startup = copy.deepcopy(startup)
                test.assertEqual(startup['kind'], 'preflight')
                test.assertEqual(startup['request'], {'version': 1, 'config_pin': test.pin})
                for invocation in self.options['invocations']:
                    joined = preflight_join(
                        test.pin, self.policy, self.options, invocation, startup['environment']
                    )
                    if test.mutator is not None:
                        test.mutator(joined)
                    decision = await self.options['persist_before_allow'](joined)
                    test.assertEqual(decision['decision'], 'allow')

            async def receive(self):
                test.receiving.set()
                if test.block_receive:
                    await asyncio.Event().wait()
                return {
                    'version': 2,
                    'sequence': 1,
                    'body': {'type': 'preflight_complete', 'runtime': dict(OBSERVED_RUNTIME)},
                }

            @property
            def closing_observations(self):
                drained = {'type': 'drained', 'engineering': True}
                return ({'version': 2, 'sequence': 2, 'body': drained},)

            async def aclose(self):
                test.closing.set()
                await test.release_close.wait()
                test.calls.append('closed')
                self.closed = True

        self.guardian = Guardian

    def current(self, connection, joined):
        self.calls.append('current')
        if self.store._policy(connection, 'brain-a') != {'mode': 'suggest', 'version': 0}:
            raise IM.ConflictError('current_policy_changed')
        return 'allow'

    def boundary(self):
        return self.m.NativeParentBoundary(
            self.pin, self.store, self.owner, scope_hash=self.scope, current=self.current
        )

    def launch(self, pin, *, kind, scratch):
        self.calls.append('release')
        self.assertEqual(pin, self.pin)
        image_policy = {'version': 1, 'path': self.pin['cli_path'], 'sha256': self.pin['cli_hash']}
        return {
            'guardian_manifest': {'engineering': True},
            'policy': {'scratch': str(scratch)},
            'image_policy': image_policy,
            'release_fingerprint': 'd' * 64,
            'qualification_hash': 'e' * 64,
        }

    async def verify(self):
        with (
            patch.object(self.m, 'qualified_launch', side_effect=self.launch),
            patch.object(self.m, 'GuardianSessionV2', self.guardian),
        ):
            return await self.boundary().verify(self.adapter)

    def records(self):
        with closing(self.rs._conn()) as connection:
            return [dict(row) for row in connection.execute('SELECT * FROM improvement_events')]

    def operations(self, name):
        return [row for row in self.records() if row['operation'] == name]

    async def test_static_admission_refuses_before_release_observation_or_guardian(self):
        self.admitted = False
        outcome = await self.verify()
        self.assertFalse(outcome['supported'])
        self.assertEqual(self.calls, ['admission'])
        self.assertEqual(self.owners, [])
        self.assertEqual(self.records(), [])

    async def test_guarded_preflight_persists_two_actual_encrypted_decisions_and_closes_before_verify(
        self,
    ):
        outcome = await self.verify()
        self.assertTrue(outcome['supported'])
        self.assertEqual(self.calls[:4], ['admission', 'release', 'current', 'start'])
        self.assertEqual(self.calls[-2:], ['closed', 'verified'])
        self.assertEqual(len(self.operations('native_image_decision')), 2)
        self.assertEqual(len(self.operations('native_preflight_evidence')), 1)
        self.assertTrue(self.owners[0].closed)

    async def test_preflight_complete_followed_by_exit7_refuses_after_durable_closing_evidence(
        self,
    ):
        self.worker_exit = 7
        with self.assertRaisesRegex(RuntimeError, 'native_preflight_exit_failed'):
            await self.verify()
        self.assertTrue(self.owners[0].closed)
        self.assertNotIn('verified', self.calls)
        evidence = self.operations('native_preflight_evidence')[0]
        stored = json.loads(evidence['result_json'])
        # The encrypted blobs hold the whole trace, closing packet included.
        raw = b''.join(self.blobs.read('brain-a', digest) for digest in stored['blob_hashes'])
        trace = json.loads(raw)
        self.assertEqual(
            [packet['body']['type'] for packet in trace], ['preflight_complete', 'drained']
        )

    async def test_captured_environment_drift_never_gets_durable_allow(self):
        def drift(joined):
            joined['dispatch']['environment_hash'] = '0' * 64
            joined['dispatch_hash'] = IM._hash(joined['dispatch'])

        self.mutator = drift
        with self.assertRaisesRegex(ValueError, 'native_parent_dispatch_drift'):
            await self.verify()
        self.assertTrue(self.owners[0].closed)
        self.assertNotIn('verified', self.calls)
        self.assertEqual(
            [row['operation'] for row in self.records()], ['native_preflight_evidence']
        )

    async def test_actual_policy_revocation_refuses_before_guardian_start(self):
        self.store.set_policy(
            self.owner, 'off', expected_version=0, event_key='policy-revoked-before-native'
        )
        with self.assertRaisesRegex(IM.ConflictError, 'current_policy_changed'):
            await self.verify()
        self.assertEqual(self.owners, [])
        self.assertNotIn('start', self.calls)

    async def test_repeated_cancellation_retains_close_and_encrypted_closing_evidence(self):
        self.block_receive = True
        self.release_close.clear()
        verifying = asyncio.create_task(self.verify())
        try:
            await asyncio.wait_for(self.receiving.wait(), 3)
            verifying.cancel()
            await asyncio.wait_for(self.closing.wait(), 3)
            verifying.cancel()
            await asyncio.sleep(0)
            self.assertFalse(verifying.done())
        finally:
            self.release_close.set()
        with self.assertRaises(asyncio.CancelledError):
            await verifying
        self.assertTrue(self.owners[0].closed)
        self.assertNotIn('verified', self.calls)
        self.assertEqual(len(self.operations('native_preflight_evidence')), 1)

    async def test_query_parent_persists_all_four_images_in_full_attempt_scope_and_keeps_closing_callback(
        self,
    ):
        import test_improvement_native_trace_checks as captures
        from improvement_native_decisions import attempt_scope, NativeImageDecisionStore
        from improvement_sandbox import worker_environment

        joins = []
        callbacks = []
        workspace = {
            'trial_id': 'genuine-trial',
            'attempt': 1,
            'input_hash': 'c' * 64,
            'path': str(self.root),
        }
        request = {'deadline_at': time.time() + 60, 'capability_hash': 'd' * 64}
        boundary = self.boundary()
        pin = self.pin

        async def before():
            pass

        async def closed(packets):
            callbacks.extend(packets)

        def align_with_launch(packets, options, receipt):
            """Rewrite a canned trace so its nonces and hashes match this launch."""
            nonces = {entry['purpose']: entry['nonce'] for entry in options['invocations']}
            for packet in packets:
                packet['launch_nonce'] = options['launch_nonce']
                body = packet['body']
                kind = body['type']
                if kind == 'launch_offer':
                    body['images'] = copy.deepcopy(options['invocations'])
                if kind in ('dispatch_observed', 'image_observed'):
                    body['nonce'] = nonces[body['purpose']]
                if kind == 'dispatch_observed':
                    environment = options['environment']
                    if body['purpose'] == 'query':
                        environment = query_environment(environment, pin, receipt)
                    body['dispatch']['environment_hash'] = IM._hash(environment)
                    body['dispatch_hash'] = IM._hash(body['dispatch'])
                if kind == 'image_observed':
                    hashed = {
                        key: packet[key] for key in ('launch_nonce', 'worker_pid', 'worker_birth')
                    }
                    for key, value in body.items():
                        if key not in ('type', 'observation_hash'):
                            hashed[key] = value
                    body['observation_hash'] = sha256_json(hashed)

        async def execution(kind, actual_request, receipt, **options):
            self.assertEqual(actual_request, request)
            self.assertEqual(options['environment'], worker_environment(self.root))
            self.assertIs(options['before_engine_start'], before)
            self.assertEqual(
                [entry['purpose'] for entry in options['invocations']], list(captures.PURPOSES)
            )
            packets = captures.trace(kind, receipt, pin, system_prompt='system')
            align_with_launch(packets, options, receipt)
            validated = captures.trace_checks.validate_native_trace(
                packets,
                kind=kind,
                receipt=receipt,
                pin=pin,
                capability_hash='d' * 64,
                system_prompt='system',
                user_prompt='user',
                data_hash=receipt['input_hash'],
            )
            for joined in validated['joins']:
                joins.append(joined)
                decision = await options['persist_before_allow'](joined)
                self.assertEqual(decision['decision'], 'allow')
            try:
                yield packets[-2]
            finally:
                await options['on_closing_observations']((packets[-1],))

        with (
            patch.object(self.m, 'qualified_launch', side_effect=self.launch),
            patch.object(self.m, 'execute_worker_v2', side_effect=execution),
        ):
            payloads = [
                payload
                async for payload in boundary.execute(
                    'trial',
                    request,
                    workspace,
                    adapter=self.adapter,
                    workspace_root=self.root,
                    brain_id='brain-a',
                    before_engine_start=before,
                    system_prompt='system',
                    tool_policy='pinned_skill',
                    on_closing_observations=closed,
                )
            ]
        self.assertEqual(payloads[0]['body']['type'], 'worker_complete')
        self.assertEqual(callbacks[0]['body']['type'], 'drained')
        full_scope = attempt_scope(
            kind='trial',
            brain_id='brain-a',
            receipt=workspace,
            config_pin=self.pin,
            capability_hash=request['capability_hash'],
        )
        self.assertNotEqual(full_scope, self.scope)
        reader = NativeImageDecisionStore(self.store)
        self.assertEqual(len(joins), 4)
        for joined in joins:
            # Each decision is readable only under the full attempt scope.
            stored = reader.read(self.owner, joined, scope_hash=full_scope)
            self.assertEqual(stored['decision'], 'allow')
            with self.assertRaises(PermissionError):
                reader.read(self.owner, joined, scope_hash=self.scope)


class NativeAdapterBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture.fixture.ImprovementStoreTests.setUp(self)
        IM.ensure(self.rs)
        self.pin = sdk_fixture.pin()

    async def test_new_registered_boundary_profile_cannot_choose_unbound_legacy_verifier(self):
        from improvement_claude import ClaudeTrialAdapter
        import improvement_native_qualifications as registrations

        pin = self.pin
        release_key = (
            sys.platform,
            pin['cli_version'],
            pin['cli_hash'],
            pin['sdk_version'],
            pin['profile_version'],
            pin['profile_hash'],
            'a' * 64,
        )
        with patch.object(registrations, 'REVIEWED_RELEASES', {release_key: 'b' * 64}):
            adapter = ClaudeTrialAdapter(pin)
            legacy = AssertionError('legacy observer selected')
            with patch.object(adapter, '_verify_with_observer', side_effect=legacy):
                outcome = adapter.verify()
        self.assertFalse(outcome['supported'])
        self.assertEqual(outcome['reason'], 'native_host_authority_unbound')

    async def test_actual_both_adapters_bind_same_loop_guarded_preflight_without_legacy_probe(self):
        from improvement_claude import ClaudeTrialAdapter
        from improvement_operation_adapter import ClaudeOperationAdapter
        import improvement_native_parent as parent

        constructed = []
        verified_on = []
        loop = asyncio.get_running_loop()

        class RecordingBoundary:
            def __init__(self, pin, assets, principal, **kwargs):
                constructed.append((pin, assets, principal, kwargs))

            async def verify(self, adapter):
                verified_on.append((asyncio.get_running_loop(), adapter.pin))
                return {'supported': True, 'capability_hash': 'c' * 64}

        def always_allow(connection, value):
            return 'allow'

        lock = asyncio.Lock()
        for adapter in (ClaudeTrialAdapter(self.pin), ClaudeOperationAdapter(self.pin)):
            with (
                patch.object(parent, 'NativeParentBoundary', RecordingBoundary),
                patch(
                    'improvement_claude._runtime_observation',
                    side_effect=AssertionError('unguarded probe'),
                ),
            ):
                adapter.bind_native_authority(
                    self.store, self.owner, scope_hash='9' * 64, current=always_allow, lock=lock
                )
                outcome = await adapter.verify_async()
                self.assertTrue(outcome['supported'])
                # Once bound, the synchronous verifier refuses inside the event loop.
                with self.assertRaisesRegex(RuntimeError, 'native_sync_preflight_in_async_context'):
                    adapter.verify()
        self.assertEqual(verified_on, [(loop, self.pin), (loop, self.pin)])
        self.assertEqual(len(constructed), 2)
        for _pin, assets, principal, kwargs in constructed:
            self.assertTrue(assets is self.store and principal is self.owner)
            self.assertIs(kwargs['lock'], lock)

    async def test_actual_prepared_new_inputs_reach_parent_and_bound_old_inputs_refuse_legacy_launch(
        self,
    ):
        from improvement_claude import ClaudeTrialAdapter
        from improvement_operation_adapter import ClaudeOperationAdapter
        from improvement_sandbox import trial_system_prompt
        from improvement_operation_profile import operation_system_prompt
        import test_improvement_operation_workspace as workspace_fixture
        import test_improvement_read_outcome_broker as manifest_fixture

        setup = workspace_fixture.OperationWorkspaceTests()
        setup.setUp()
        self.addCleanup(setup.doCleanups)
        executed = []
        marker = {'version': 2, 'body': {'type': 'engineering_passthrough'}}
        config_hash = IM._hash(self.pin)

        class PassthroughBoundary:
            async def execute(self, kind, request, receipt, **kwargs):
                executed.append((kind, request, receipt, kwargs))
                yield marker

        async def before():
            raise AssertionError('adapter moved accounting outside host')

        async def closing(packets):
            pass

        def trial_case(modern):
            manifest = manifest_fixture.manifest(4 if modern else 1)
            if not modern:
                manifest.pop('effective_view')
            manifest['engine_config_hash'] = config_hash
            barrier = setup.barrier
            identifier = 'new-trial' if modern else 'old-trial'
            receipt = barrier.prepare(identifier, 1, manifest)
            self.addCleanup(barrier.cleanup, identifier, 1)
            adapter = ClaudeTrialAdapter(
                self.pin, workspace_root=barrier.root, before_engine_start=before
            )
            adapter._native_boundary = PassthroughBoundary()
            return receipt, adapter, trial_system_prompt(manifest), 'pinned_skill'

        def operation_case(modern):
            manifest = workspace_fixture.materialization()
            manifest.update(version=2 if modern else 1, engine_config_hash=config_hash)
            workspace = setup.workspace()
            receipt = workspace.prepare('operation-1', 1 if modern else 2, manifest)
            self.addCleanup(workspace.cleanup_proven, 'operation-1', receipt['attempt'], receipt)
            adapter = ClaudeOperationAdapter(
                self.pin, workspace=workspace, before_engine_start=before
            )
            adapter._native._native_boundary = PassthroughBoundary()
            return receipt, adapter, operation_system_prompt(manifest), 'fixture_only'

        async def run(adapter, request, receipt):
            return [
                value
                async for value in adapter.execute(
                    request, receipt, on_closing_observations=closing
                )
            ]

        for kind, build, identity in (
            ('trial', trial_case, TRIAL_REQUEST_KEYS),
            ('operation', operation_case, OPERATION_REQUEST_KEYS),
        ):
            for modern in (True, False):
                receipt, adapter, wanted_prompt, wanted_policy = build(modern)
                request = {
                    'version': 1,
                    **{key: receipt[key] for key in identity},
                    'deadline_at': time.time() + 60,
                    'engine_config_hash': config_hash,
                    'capability_hash': 'c' * 64,
                }
                with patch(
                    'improvement_native_transport.execute_worker',
                    side_effect=AssertionError('legacy launch'),
                ):
                    if not modern:
                        # Old-format inputs are refused rather than sent to the legacy path.
                        with self.assertRaisesRegex(
                            ValueError, kind + '_native_parent_legacy_input'
                        ):
                            await run(adapter, request, receipt)
                        continue
                    outcome = await run(adapter, request, receipt)
                self.assertEqual(outcome, [marker])
                self.assertIs(outcome[0], marker)
                seen_kind, seen_request, seen_receipt, seen_options = executed[-1]
                self.assertEqual((seen_kind, seen_request, seen_receipt), (kind, request, receipt))
                self.assertEqual(seen_options['system_prompt'], wanted_prompt)
                self.assertEqual(seen_options['tool_policy'], wanted_policy)
                self.assertIs(seen_options['on_closing_observations'], closing)
                self.assertIs(seen_options['before_engine_start'], before)
        self.assertEqual(len(executed), 2)


if __name__ == '__main__':
    unittest.main()
