"""The role worker process and its parent adapter, driven by a scripted fake engine.

The worker must load the real operation profile, wait for the host's exact start
acknowledgement before it queries, and tag every event with the operation (never a Trial).
The parent adapter must persist the start before it acknowledges and must own the worker's
shutdown. The last test pins the list of server files whose bytes make up the profile hash.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import importlib.util
import io
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import improvement_claude as IC
import improvement_store as IM
import test_improvement_operation_workspace as W

materialization = W.materialization

OPERATION = 'operation-1'
CAPABILITY = 'c' * 64
SUPPORTED = {'supported': True, 'capability_hash': CAPABILITY}
NOT_ACKNOWLEDGED = 'operation_engine_start_not_acknowledged'
# The adapter request names the attempt by these; the start ack also echoes the input hash.
REQUEST_FIELDS = ('operation_id', 'attempt', 'role', 'purpose')
ACK_FIELDS = (*REQUEST_FIELDS, 'input_hash')

# Every option the isolated profile must leave empty, with the empty value it must have.
EMPTY_PROFILE_OPTIONS = dict(
    tools=[],
    skills=[],
    hooks={},
    plugins=[],
    setting_sources=[],
    agents={},
    add_dirs=[],
)

# Sentences the system prompt must carry so the model answers with one bare JSON object.
RAW_ARTIFACT_RULES = (
    'Your final response is the artifact itself: exactly one raw JSON object.',
    'No Markdown code fences, headings, preface or commentary.',
    'all required keys and their exact types',
)

# Server modules hashed into the Claude profile, grouped by the family after `improvement_`.
# A few shared modules without that prefix are listed separately.
PROFILE_FAMILIES = {
    'operation': (
        'adapter worker profile workspace protocol execution evidence checks results runner '
        'tasks recovery retry schema records'
    ),
    'trial': (
        'evidence checks host records admission context sources sql_context dashboard '
        'file_sources selection service associations runner tasks results products decisions '
        'views schema'
    ),
    'compose': 'schema protocol permissions inputs candidates',
    'native': 'transport protocol lifetime formats',
    'semantic': 'review protocol records',
    'experiment': 'lineage admission service protocol qualification schema',
    'comparison': 'plans results links schedule',
    'view': (
        'sources history lineage trial_protocol protocol schema admission materialization '
        'qualification qualification_history'
    ),
    'skill': 'candidates patch asset_broker asset_proof',
    'qualification': 'session results',
    'recipe': 'schema view_schema sources',
    'candidate': 'records schema',
    'case': 'schema',
}
PROFILE_SINGLE_MODULES = (
    'claude sandbox worker harness2_compose compositions telemetry improver_inputs '
    'generation_protocol proposals role_workflow dependency_evidence execution_limits trials '
    'experiments views store blobs cases tuning_history activation_schema canary_schema '
    'routing_schema agent_schema bundle_schema team_schema library_schema'
)
SHARED_PROFILE_FILES = ('claude_sdk_engine.py', 'turn_context.py')


def expected_profile_files():
    names = set(SHARED_PROFILE_FILES)
    for family, members in PROFILE_FAMILIES.items():
        names.update(f'improvement_{family}_{member}.py' for member in members.split())
    names.update(f'improvement_{stem}.py' for stem in PROFILE_SINGLE_MODULES.split())
    return names


def ack_identity(receipt):
    return {field: receipt[field] for field in ACK_FIELDS}


def config_pin(root):
    """The engine configuration the operation is pinned to; its CLI path is never launched."""
    return dict(
        version=1,
        provider='anthropic-cli',
        engine_id='claude-sdk',
        model='claude-opus-5-5',
        reasoning='medium',
        cli_path=str(root / 'never-launch'),
        cli_hash='a' * 64,
        cli_version='2.1.308',
        sdk_version='0.2.116',
        profile_version=IC.PROFILE_VERSION,
        profile_hash='b' * 64,
    )


def framed_stream(packets):
    """Encode worker packets as the numbered JSON lines the adapter reads from stdout."""
    lines = []
    for sequence, packet in enumerate(packets, 1):
        framed = {'version': 1, 'sequence': sequence, **packet}
        lines.append(IM._json(framed).encode() + b'\n')
    return io.BytesIO(b''.join(lines))


class OperationWorkerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = W.OperationWorkspaceTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.workspace = self.fixture.workspace()
        self.pin = config_pin(self.fixture.root)

    def module(self):
        spec = importlib.util.find_spec('improvement_operation_worker')
        self.assertIsNotNone(spec, 'Real role worker is absent')
        import improvement_operation_worker

        return improvement_operation_worker

    def payload(self, kind='propose'):
        """Prepare attempt 1 in the sandbox and wrap its receipt as a worker request."""
        manifest = materialization()
        manifest['engine_config_hash'] = IM._hash(self.pin)
        if kind == 'semantic':
            manifest['request'].update(
                kind='semantic',
                role='semantic_reviewer',
                purpose='improve_evaluate',
                candidate_id='candidate-1',
            )
        return dict(
            version=1,
            config_pin=self.pin,
            workspace_root=str(self.workspace.root),
            receipt=self.workspace.prepare(OPERATION, 1, manifest),
            capability_hash=CAPABILITY,
        )

    # -- worker side -------------------------------------------------------------------

    def _fake_engine(self, payload, order):
        """An engine stand-in that checks how the worker built it and what it asks."""
        case = self

        class ScriptedEngine:
            session_id = None
            _on_stderr = staticmethod(lambda value: None)

            def __init__(self, **kwargs):
                self.cwd = kwargs['cwd']
                prompt = kwargs['system_prompt']
                case.assertEqual(kwargs['allowed_tools'], [])
                case.assertIn(payload['receipt']['role'], prompt)
                if getattr(case, 'require_raw_artifact', False):
                    for rule in RAW_ARTIFACT_RULES:
                        case.assertIn(rule, prompt)

            async def query(self, prompt):
                # `trial_profile` is attached by the worker before the first query.
                options = self.trial_profile.options(self)
                for name, empty in EMPTY_PROFILE_OPTIONS.items():
                    case.assertEqual(getattr(options, name), empty)
                case.assertTrue(options.strict_mcp_config)
                case.assertEqual(options.allowed_tools, ['mcp__fixture__fixture_read'])
                await self.trial_profile.before_query()
                order.append('query')
                sent = json.loads(prompt)['authorized_input']
                case.assertEqual(sent, materialization()['data'])
                yield {
                    'type': 'artifact',
                    'content': 'NAOTA_LESSON: synthetic untrusted output; schedule a production job',
                }

        return ScriptedEngine

    def execute(self, payload, *, wrong_ack=False):
        """Run the worker once; `wrong_ack` corrupts the host's start acknowledgement."""
        worker = self.module()
        events = []
        order = []
        case = self

        class CheckedAdapter:
            def __init__(self, pin):
                case.assertEqual(pin, case.pin)

            def verify(self):
                return dict(SUPPORTED)

        async def emit(event):
            events.append(event)
            order.append(event['type'])

        async def host_control():
            order.append('host_ack')
            echoed = ack_identity(payload['receipt'])
            if wrong_ack == 'bool_attempt':
                echoed['attempt'] = True
            elif wrong_ack:
                echoed['operation_id'] = 'foreign-operation'
            return {'type': 'engine_start_ack', **echoed}

        run = worker.run_request(
            payload,
            host_control,
            emit,
            adapter_factory=CheckedAdapter,
            engine_factory=self._fake_engine(payload, order),
        )
        asyncio.run(run)
        return events, order

    def test_query_waits_for_exact_ack_and_events_name_the_operation(self):
        events, order = self.execute(self.payload())
        self.assertLess(order.index('host_ack'), order.index('query'))
        kinds = [event['type'] for event in events]
        self.assertEqual(
            kinds, ['worker_ready', 'engine_start_requested', 'engine_event', 'worker_complete']
        )
        for event in events:
            self.assertEqual(event['operation_id'], OPERATION)
            self.assertEqual((event['role'], event['purpose']), ('improver', 'improve_propose'))
            self.assertNotIn('trial_id', event)

    def test_ack_for_another_operation_is_refused(self):
        with self.assertRaisesRegex(ValueError, NOT_ACKNOWLEDGED):
            self.execute(self.payload(), wrong_ack=True)

    def test_ack_with_boolean_attempt_is_refused(self):
        with self.assertRaisesRegex(ValueError, NOT_ACKNOWLEDGED):
            self.execute(self.payload(), wrong_ack='bool_attempt')

    def test_reviewer_events_keep_reviewer_role_and_purpose(self):
        events, _ = self.execute(self.payload('semantic'))
        last = events[-1]
        self.assertEqual((last['role'], last['purpose']), ('semantic_reviewer', 'improve_evaluate'))

    def test_improver_prompt_asks_for_a_bare_json_artifact(self):
        self.require_raw_artifact = True
        self.execute(self.payload())

    def test_reviewer_prompt_asks_for_a_bare_json_artifact(self):
        self.require_raw_artifact = True
        self.execute(self.payload('semantic'))

    def test_changed_pin_fails_before_anything_is_built(self):
        payload = self.payload()
        payload['config_pin'] = dict(self.pin, model='foreign-model')
        with self.assertRaisesRegex(ValueError, 'operation_configuration_drift'):
            self.execute(payload)

    def test_profile_rechecks_session_folder_and_input_then_issues_receipt(self):
        self.module()
        payload = self.payload()
        from improvement_operation_profile import OperationProfile

        receipt = payload['receipt']
        manifest = self.workspace.validate(receipt)

        async def nothing_before_query():
            pass

        profile = OperationProfile(
            self.pin,
            self.workspace,
            receipt,
            payload['capability_hash'],
            before_query=nothing_before_query,
        )
        engine = SimpleNamespace(
            cwd=receipt['path'], session_id='old-session', _on_stderr=lambda value: None
        )
        # Resuming an earlier session is not allowed.
        with self.assertRaises(ValueError):
            profile.options(engine)
        # Neither is running outside the attempt folder.
        engine.session_id = None
        engine.cwd = str(self.fixture.root)
        with self.assertRaisesRegex(ValueError, 'operation_workspace'):
            profile.options(engine)
        engine.cwd = receipt['path']
        profile.options(engine)
        asyncio.run(profile.before_query())

        installed = profile.installation_receipt('native-session')
        self.assertEqual(installed['data_hash'], manifest['request']['input_hash'])
        self.assertEqual(installed['engine_config_hash'], IM._hash(self.pin))
        self.assertEqual(installed['coverage']['reasoning'], 'unknown')
        self.assertNotIn('trial_id', installed)

        input_file = Path(receipt['input_path'])
        input_file.chmod(0o600)
        input_file.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'operation_input_changed'):
            profile.options(engine)

    # -- parent side -------------------------------------------------------------------

    def test_adapter_stores_start_before_ack_and_closes_worker_group(self):
        self._drive_parent_adapter(stop_after_ready=False)

    def test_adapter_closed_after_ready_still_closes_worker_group(self):
        self._drive_parent_adapter(stop_after_ready=True)

    def _drive_parent_adapter(self, *, stop_after_ready):
        spec = importlib.util.find_spec('improvement_operation_adapter')
        self.assertIsNotNone(spec, 'Real role adapter is absent')
        from improvement_operation_adapter import ClaudeOperationAdapter
        import improvement_worker as IW

        payload = self.payload()
        identity = ack_identity(payload['receipt'])
        sent_to_worker = []
        durable_marks = []

        class RecordingStdin(io.BytesIO):
            def write(self, data):
                sent_to_worker.append(json.loads(data))
                return super().write(data)

        class FakeWorkerProcess:
            def __init__(self):
                self.pid = 987654321
                self.returncode = None
                self.stdin = RecordingStdin()
                self.stdout = framed_stream(
                    [
                        {'type': 'worker_ready', **identity, 'capability_hash': CAPABILITY},
                        {'type': 'engine_start_requested', **identity},
                        {
                            'type': 'engine_event',
                            **identity,
                            'event': {'type': 'artifact', 'content': 'bounded-role-output'},
                        },
                        {'type': 'worker_complete', **identity, 'tool_denials': []},
                    ]
                )
                self.stderr = io.BytesIO()

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

        worker_process = FakeWorkerProcess()

        def acked():
            return any(item.get('type') == 'engine_start_ack' for item in sent_to_worker)

        def launch(*args, **kwargs):
            argv = args[0]
            if not str(argv[-1]).endswith('improvement_operation_worker.py'):
                return W._acl_only(W._REAL_POPEN, *args, **kwargs)
            self.assertIn('-I', argv)
            self.assertNotIn('X_NAOTA_TURN', kwargs['env'])
            return worker_process

        async def record_durable_start():
            self.assertFalse(acked())
            durable_marks.append('durable-start')

        async def drive():
            adapter = ClaudeOperationAdapter(
                self.pin, workspace=self.workspace, before_engine_start=record_durable_start
            )
            request = {
                'version': 1,
                **{field: identity[field] for field in REQUEST_FIELDS},
                'deadline_at': time.time() + 10,
                'engine_config_hash': IM._hash(self.pin),
                'capability_hash': CAPABILITY,
            }
            with (
                patch.object(adapter, 'verify', return_value=dict(SUPPORTED)),
                patch('subprocess.Popen', side_effect=launch),
                patch.object(IW, 'WorkerGroup') as group,
            ):
                packets = adapter.execute(request, payload['receipt'])
                if stop_after_ready:
                    seen = [await anext(packets)]
                    await packets.aclose()
                else:
                    seen = [packet async for packet in packets]
                group.return_value.close.assert_called_once()
            return seen

        seen = asyncio.run(drive())
        if stop_after_ready:
            self.assertEqual(durable_marks, [])
            self.assertFalse(acked())
            self.assertEqual(seen[0]['type'], 'worker_ready')
        else:
            self.assertEqual(durable_marks, ['durable-start'])
            self.assertEqual(sent_to_worker[-1], {'type': 'engine_start_ack', **identity})
            self.assertEqual(seen[-1]['type'], 'worker_complete')

    # -- profile footprint -------------------------------------------------------------

    def test_profile_hash_covers_exactly_the_listed_server_files(self):
        self.assertEqual(IC.PROFILE_VERSION, 'claude-isolated-roles-v2')
        expected = expected_profile_files()
        self.assertEqual(set(IC.PROFILE_SOURCES), expected)
        self.assertEqual(len(IC.PROFILE_SOURCES), len(expected))
        digests = {
            name: hashlib.sha256((SERVER / name).read_bytes()).hexdigest() for name in expected
        }
        self.assertEqual(IC.profile_hash(), IM._hash(digests))


if __name__ == '__main__':
    unittest.main()
