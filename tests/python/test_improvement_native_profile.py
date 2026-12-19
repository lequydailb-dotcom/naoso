"""The profile binding builds a real SDK client on NAOTA's owned transport.

Capture and process IO are fakes, so no native process or account query runs. The
binding must record proof that exactly the expected first user message was written.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib
import json
import os
import sys
import unittest

import test_improvement_native_sdk as sdk_fixture

try:
    profile_module = importlib.import_module('improvement_native_profile')
except ModuleNotFoundError as error:
    if error.name != 'improvement_native_profile':
        raise
    profile_module = None

WRAPPED_PROMPT = 'Exact wrapper \u0111\u1ed1i so\u00e1t\r\n'
OPERATION_IDENTITY = {
    'operation_id': 'op-native',
    'attempt': 1,
    'role': 'improver',
    'purpose': 'improve_propose',
    'input_hash': 'b' * 64,
}
DATA_HASH = 'c' * 64


def user_frame(prompt=WRAPPED_PROMPT):
    """The single JSON line the SDK sends for a user turn."""
    message = {
        'type': 'user',
        'message': {'role': 'user', 'content': prompt},
        'parent_tool_use_id': None,
        'session_id': 'default',
    }
    return json.dumps(message) + '\n'


def last_capture():
    return sdk_fixture.Capture.instances[-1]


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated, 'owned SDK transport requires isolated Windows driver'
)
class NativeProfileTests(unittest.IsolatedAsyncioTestCase):
    # Borrow the SDK fixture's setup and helpers without inheriting its tests.
    _sdk_tests = sdk_fixture.NativeSDKTests
    asyncSetUp = _sdk_tests.asyncSetUp
    asyncTearDown = _sdk_tests.asyncTearDown
    preflight = _sdk_tests.preflight
    options = _sdk_tests.options
    policy = _sdk_tests.policy
    connect = _sdk_tests.connect

    def binding(self, **overrides):
        self.assertIsNotNone(profile_module, 'native profile binding missing')
        arguments = {
            'kind': 'operation',
            'identity': dict(OPERATION_IDENTITY),
            'data_hash': DATA_HASH,
            'user_prompt': WRAPPED_PROMPT,
            'environment': dict(self.env),
            'query_policy': self.policy(),
        }
        arguments.update(overrides)
        return profile_module.NativeProfileBinding(self.owner, **arguments)

    def frame(self, prompt=WRAPPED_PROMPT):
        # Other test files borrow this method by name (NativeProfileTests.frame).
        return user_frame(prompt)

    async def connected_binding(self):
        await self.preflight()
        binding = self.binding()
        client = binding.create_client(self.options())
        await self.connect(client._custom_transport)
        return binding, client._custom_transport

    async def test_actual_sdk_client_uses_owned_transport_without_mutating_initial_options(self):
        from claude_agent_sdk import ClaudeSDKClient

        await self.preflight()
        binding = self.binding()
        caller_options = self.options()
        caller_options.env = {'AMBIENT_VALUE': 'must-not-reach-child'}
        client = binding.create_client(caller_options)
        transport_options = client._custom_transport._options

        self.assertIs(type(client), ClaudeSDKClient)
        self.assertIs(client.options, caller_options)
        # The caller's options object is left exactly as given ...
        self.assertEqual(caller_options.env, {'AMBIENT_VALUE': 'must-not-reach-child'})
        # ... while the transport runs on the pinned environment and stdio prompts.
        self.assertEqual(transport_options.env, self.env)
        self.assertIsNone(caller_options.permission_prompt_tool_name)
        self.assertEqual(transport_options.permission_prompt_tool_name, 'stdio')
        self.assertIsNone(binding.completed_delivery)

        await self.connect(client._custom_transport)
        self.assertEqual(last_capture().kwargs['env']['HOME'], self.env['HOME'])

    async def test_completed_exact_initial_write_records_unparsed_hash_and_no_live_handles(self):
        binding, transport = await self.connected_binding()
        # A control request is not the user message, so no proof yet.
        await transport.write('{"type":"control_request"}\n')
        self.assertIsNone(binding.completed_delivery)

        await transport.write(user_frame())
        proof = binding.completed_delivery
        expected_frame_hash = hashlib.sha256(user_frame().encode()).hexdigest()
        self.assertEqual(proof['identity']['operation_id'], 'op-native')
        self.assertEqual(proof['native_pid'], transport._process.pid)
        self.assertEqual(proof['native_birth'], 202)
        self.assertEqual(proof['wire_session_id'], 'default')
        self.assertEqual(proof['user_frame_hash'], expected_frame_hash)
        self.assertEqual(proof['dispatch_nonce'], self.channels['query']._nonce)
        self.assertEqual(proof['coverage']['provider_acceptance'], 'unknown')
        self.assertFalse({'hfile', 'hprocess', 'hthread'} & proof.keys())

        # The proof handed out is a copy and carries only hashes, never the prompt.
        proof['identity']['attempt'] = 99
        self.assertEqual(binding.completed_delivery['identity']['attempt'], 1)
        self.assertNotIn('Exact wrapper', json.dumps(binding.completed_delivery))

    async def test_modified_full_user_wrapper_refuses_delivery_proof_after_real_transport_write(
        self,
    ):
        binding, transport = await self.connected_binding()
        with self.assertRaises(OSError):
            await transport.write(user_frame('Altered wrapper'))
        self.assertIsNone(binding.completed_delivery)
        self.assertTrue(last_capture().closed)

    async def test_failed_initial_dispatch_has_no_completed_delivery(self):
        binding, transport = await self.connected_binding()
        transport._process.stdin.error = OSError('synthetic send failure')
        with self.assertRaises(OSError):
            await transport.write(user_frame())
        self.assertIsNone(binding.completed_delivery)

    async def test_single_factory_and_duplicate_user_never_replace_first_write_proof(self):
        binding, transport = await self.connected_binding()
        with self.assertRaises((ValueError, OSError)):
            binding.create_client(self.options())
        await transport.write(user_frame())
        first_proof = binding.completed_delivery
        with self.assertRaises(OSError):
            await transport.write(user_frame())
        self.assertEqual(binding.completed_delivery, first_proof)

    async def test_constructor_binds_exact_runtime_environment_and_query_pins(self):
        pinned_policy = self.policy()
        rejected_overrides = (
            {'kind': 'preflight'},
            {'environment': {**self.env, 'EXTRA': 'value'}},
            {'query_policy': {**pinned_policy, 'model': 'foreign'}},
            {'query_policy': {**pinned_policy, 'reasoning': 'low'}},
            {'query_policy': {**pinned_policy, 'tool_policy': 'pinned_skill'}},
            {'identity': {'operation_id': 'other', 'attempt': True, 'input_hash': 'b' * 64}},
            {'data_hash': 'invalid'},
        )
        for overrides in rejected_overrides:
            with self.subTest(fields=list(overrides)), self.assertRaises((ValueError, TypeError)):
                self.binding(**overrides)

    async def test_static_delivery_validation_rejects_drift_without_claiming_execution_authority(
        self,
    ):
        binding, transport = await self.connected_binding()
        await transport.write(user_frame())
        proof = binding.completed_delivery
        expected = {
            'kind': 'operation',
            'identity': proof['identity'],
            'data_hash': DATA_HASH,
            'user_prompt': WRAPPED_PROMPT,
        }
        self.assertEqual(profile_module.validate_input_delivery(proof, **expected), proof)

        tampered_fields = [
            ('native_pid', True),
            ('wire_session_id', 'foreign'),
            ('user_frame_hash', 'd' * 64),
            ('user_prompt_hash', 'd' * 64),
            ('data_hash', 'd' * 64),
            ('unexpected', 'raw-handle'),
            ('identity', {**proof['identity'], 'attempt': True}),
        ]
        for field, bad_value in tampered_fields:
            tampered = copy.deepcopy(proof)
            tampered[field] = bad_value
            with self.subTest(key=field), self.assertRaises(ValueError):
                profile_module.validate_input_delivery(tampered, **expected)

    async def test_factory_failure_is_one_shot_and_does_not_launch_without_preflight(self):
        binding = self.binding()
        # Without preflight the factory fails, and that failure uses up its one chance.
        with self.assertRaises(OSError):
            binding.create_client(self.options())
        await self.preflight()
        with self.assertRaises((ValueError, OSError)):
            binding.create_client(self.options())
        self.assertEqual(len(sdk_fixture.Capture.instances), 2)


if __name__ == '__main__':
    unittest.main()
