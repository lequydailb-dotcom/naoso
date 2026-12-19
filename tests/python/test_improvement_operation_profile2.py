"""Real operation2 workspace and profile with an engineering binding seam; nothing native runs."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import improvement_operation_protocol as protocol
import improvement_operation_profile as op_mod
from improvement_native_protocol import _ENV_FIXED, _ENV_PATHS
from improvement_store import _hash, _json
import test_improvement_operation_workspace as workspace_mod


class EngineeringOperationBinding:
    instances = []

    def __init__(self, runtime, **arguments):
        if runtime == 'reject':
            raise ValueError('engineering_rejected')
        self.runtime, self.arguments = runtime, copy.deepcopy(arguments)
        self.delivery = None
        self.clients = []
        self.__class__.instances.append(self)

    def create_client(self, options):
        self.clients.append(options)
        return self

    @property
    def completed_delivery(self):
        return copy.deepcopy(self.delivery)


class OperationProfileTwoTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workspace_mod.OperationWorkspaceTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.boundary = []

    def installation(self, version=2):
        sandbox = self.fixture.workspace()
        item_value = workspace_mod.materialization()
        item_value['version'] = version
        conf = {
            'version': 1,
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'selected-operation-model',
            'reasoning': 'high',
            'cli_path': str(self.fixture.root / 'unused.exe'),
            'cli_hash': 'a' * 64,
            'cli_version': 'engineering',
            'sdk_version': '0.2.116',
            'profile_version': 'engineering',
            'profile_hash': 'b' * 64,
        }
        item_value['engine_config_hash'] = _hash(conf)
        ticket = sandbox.prepare('operation-1', 1, item_value)
        self.addCleanup(sandbox.cleanup_proven, 'operation-1', 1, ticket)

        async def acknowledge():
            self.boundary.append('ack')

        settings = op_mod.OperationProfile(
            conf, sandbox, ticket, 'c' * 64, before_query=acknowledge
        )
        driver = SimpleNamespace(session_id=None, cwd=ticket['path'], _on_stderr=lambda text: None)
        return settings, driver, item_value, ticket

    def bind(self, profile, runtime=None):
        env_vars = {**dict.fromkeys(_ENV_PATHS, 'engineering-exact-path'), **_ENV_FIXED}
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringOperationBinding):
            profile.bind_native_runtime(
                object() if runtime is None else runtime, environment=env_vars
            )
        return EngineeringOperationBinding.instances[-1], env_vars

    def test_input2_accepts_only_exact_v1_field_and_data_contract_without_upgrading_v1(self):
        previous = workspace_mod.materialization()
        item_value = {**previous, 'version': 2}
        self.assertEqual(protocol.operation_materialization(previous), previous)
        self.assertEqual(protocol.operation_materialization(item_value), item_value)
        self.assertNotEqual(_hash(item_value), _hash(previous))
        for deltas in (
            {'version': True},
            {'version': 3},
            {'native_ready': True},
            {'data': {'task': 'unhashed replacement'}},
            {'learning_origin': 'trial'},
        ):
            with self.subTest(changes=deltas), self.assertRaises(ValueError):
                protocol.operation_materialization({**item_value, **deltas})
        self.assertEqual(protocol.operation_request(item_value['request']), previous['request'])

    def test_two_options_and_start_fail_closed_without_native_binding(self):
        settings, driver, _, _ = self.installation()
        self.assertFalse(hasattr(settings, 'create_client'))
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            settings.options(driver)
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            asyncio.run(settings.before_query())
        self.assertEqual(self.boundary, [])

    def test_policy_identity_data_and_normal_user_input_bind_actual_operation(self):
        settings, driver, item_value, ticket = self.installation()
        with patch.object(
            settings._native,
            'bind_native_runtime',
            side_effect=AssertionError('Trial4 binder is not operation authority'),
        ):
            binder, env_vars = self.bind(settings)
        wanted = {
            'version': 2,
            'cli_path': settings.pin['cli_path'],
            'model': settings.pin['model'],
            'reasoning': settings.pin['reasoning'],
            'prompt_hash': hashlib.sha256(settings.system_prompt.encode()).hexdigest(),
            'cwd': ticket['path'],
            'tools': ['mcp__fixture__fixture_read'],
            'tool_policy': 'fixture_only',
        }
        self.assertEqual(
            binder.arguments,
            {
                'kind': 'operation',
                'identity': {
                    lookup_key: ticket[lookup_key]
                    for lookup_key in ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
                },
                'data_hash': item_value['request']['input_hash'],
                'user_prompt': settings.user_prompt(),
                'environment': env_vars,
                'query_policy': wanted,
            },
        )
        self.assertNotEqual(binder.arguments['data_hash'], ticket['input_hash'])
        opts = settings.options(driver)
        self.assertIs(settings.create_client(opts), binder)
        self.assertEqual(opts.allowed_tools, ['mcp__fixture__fixture_read'])
        self.assertEqual(set(opts.mcp_servers), {'fixture'})

    def test_environment_options_and_handoff_snapshots_are_defensive(self):
        settings, driver, _, _ = self.installation()
        binder, env_vars = self.bind(settings)
        env_vars['HOME'] = 'caller mutation'
        opts = settings.options(driver)
        self.assertEqual(opts.env, binder.arguments['environment'])
        opts.env['HOME'] = 'options mutation'
        self.assertEqual(settings.options(driver).env, binder.arguments['environment'])
        self.assertIsNone(settings.installation_receipt('session-a')['native_input_delivery'])
        binder.delivery = {'version': 1, 'engineering_only': 'completed-original-write'}
        ticket = settings.installation_receipt('session-a')
        ticket['native_input_delivery'].clear()
        self.assertEqual(
            settings.installation_receipt('session-a')['native_input_delivery'], binder.delivery
        )

    def test_binding_is_once_before_options_start_and_failed_bind_has_no_factory(self):
        settings, driver, _, _ = self.installation()
        with self.assertRaises(ValueError):
            self.bind(settings, 'reject')
        self.assertFalse(hasattr(settings, 'create_client'))
        self.bind(settings)
        settings.options(driver)
        with self.assertRaises(ValueError):
            self.bind(settings)
        asyncio.run(settings.before_query())
        self.assertEqual(self.boundary, ['ack'])
        with self.assertRaises(ValueError):
            asyncio.run(settings.before_query())

    def test_observe_emits_receipt2_with_exact_old_fields_plus_handoff_and_raw_null_usage(self):
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

        settings, driver, _, _ = self.installation()
        binder, _ = self.bind(settings)
        settings.options(driver)
        occurrences = settings.observe(
            SystemMessage(
                'init', {'tools': ['mcp__fixture__fixture_read'], 'session_id': 'session-a'}
            )
        )
        occurrences += settings.observe(
            AssistantMessage(
                [TextBlock('interim')], model=settings.pin['model'], session_id='session-a'
            )
        )
        binder.delivery = {'version': 1, 'engineering_only': 'completed-original-write'}
        occurrences += settings.observe(
            ResultMessage('success', 0, 0, False, 1, 'session-a', result='{"value":1}\r\n')
        )
        occurrence = next(
            entry for entry in occurrences if entry['type'] == 'operation_installation_receipt'
        )
        ticket = occurrence['receipt']
        self.assertEqual(set(ticket), op_mod.RECEIPT_FIELDS | {'native_input_delivery'})
        self.assertEqual(ticket['version'], 2)
        self.assertEqual(occurrence['hash'], _hash(ticket))
        self.assertEqual(ticket['native_input_delivery'], binder.delivery)
        self.assertIsNone(ticket['actual_reasoning'])
        self.assertEqual(ticket['coverage']['reasoning'], 'unknown')
        self.assertIsNone(next(entry for entry in occurrences if entry['type'] == 'usage')['usage'])
        self.assertLess(
            occurrences.index(occurrence),
            next(i for i, entry in enumerate(occurrences) if entry['type'] == 'terminal'),
        )
        self.assertFalse(any(entry['type'] == 'installation_receipt' for entry in occurrences))

    def test_legacy1_keys_prompt_tools_environment_and_absent_factory_remain_exact(self):
        settings, driver, spec, _ = self.installation(1)
        self.assertFalse(hasattr(settings, 'create_client'))
        with self.assertRaises(ValueError):
            self.bind(settings)
        opts = settings.options(driver)
        self.assertEqual(opts.env, {})
        self.assertEqual(opts.allowed_tools, ['mcp__fixture__fixture_read'])
        self.assertEqual(set(settings.installation_receipt('session-a')), op_mod.RECEIPT_FIELDS)
        self.assertEqual(settings.installation_receipt('session-a')['version'], 1)
        self.assertEqual(
            settings.user_prompt(),
            _json({'request': spec['request'], 'authorized_input': spec['data']}),
        )


if __name__ == '__main__':
    unittest.main()
