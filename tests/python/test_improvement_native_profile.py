"""NativeProfileBinding hands out a genuine SDK client wired to NAOTA's own transport.

Process IO and the capture object are fakes from the SDK fixture, so no CLI starts and no
account is queried. What is checked is the delivery proof: the binding must record, as hashes
only, that the very first user message written was exactly the expected wrapped prompt.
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


def load_profile_module():
    """Import improvement_native_profile, or None when that module itself is absent."""
    try:
        return importlib.import_module('improvement_native_profile')
    except ModuleNotFoundError as missing:
        if missing.name == 'improvement_native_profile':
            return None
        raise


profile_module = load_profile_module()

WRAPPED_PROMPT = 'Exact wrapper \u0111\u1ed1i so\u00e1t\r\n'
DATA_HASH = 'c' * 64
FOREIGN_HASH = 'd' * 64
OPERATION_IDENTITY = dict(
    operation_id='op-native',
    attempt=1,
    role='improver',
    purpose='improve_propose',
    input_hash='b' * 64,
)
HANDLE_KEYS = {'hfile', 'hprocess', 'hthread'}
AMBIENT_ENV = {'AMBIENT_VALUE': 'must-not-reach-child'}
RUNS_ONLY_IN_ISOLATED_WINDOWS = os.name == 'nt' and sys.flags.isolated


def user_frame(prompt=WRAPPED_PROMPT):
    """Serialise one user turn the same way the SDK puts it on the wire."""
    turn = dict(
        type='user',
        message=dict(role='user', content=prompt),
        parent_tool_use_id=None,
        session_id='default',
    )
    return json.dumps(turn) + '\n'


def sha256_of(text):
    return hashlib.sha256(text.encode()).hexdigest()


def newest_capture():
    return sdk_fixture.Capture.instances[-1]


@unittest.skipUnless(
    RUNS_ONLY_IN_ISOLATED_WINDOWS, 'owned SDK transport requires isolated Windows driver'
)
class NativeProfileTests(unittest.IsolatedAsyncioTestCase):
    # These six helpers are copied from the SDK suite so its own tests are not inherited.
    # test_improvement_trial_profile5 borrows them, and frame, from this class by name.
    asyncSetUp = sdk_fixture.NativeSDKTests.asyncSetUp
    asyncTearDown = sdk_fixture.NativeSDKTests.asyncTearDown
    preflight = sdk_fixture.NativeSDKTests.preflight
    options = sdk_fixture.NativeSDKTests.options
    policy = sdk_fixture.NativeSDKTests.policy
    connect = sdk_fixture.NativeSDKTests.connect

    def frame(self, prompt=WRAPPED_PROMPT):
        return user_frame(prompt)

    def make_binding(self, **changes):
        """A binding for the standard operation, with any constructor argument replaced."""
        self.assertIsNotNone(profile_module, 'native profile binding missing')
        constructor_args = dict(
            kind='operation',
            identity=dict(OPERATION_IDENTITY),
            data_hash=DATA_HASH,
            user_prompt=WRAPPED_PROMPT,
            environment=dict(self.env),
            query_policy=self.policy(),
        )
        constructor_args.update(changes)
        return profile_module.NativeProfileBinding(self.owner, **constructor_args)

    async def binding_with_open_transport(self):
        """Preflight, create the client, connect it, and return (binding, transport)."""
        await self.preflight()
        bound = self.make_binding()
        owned_transport = bound.create_client(self.options())._custom_transport
        await self.connect(owned_transport)
        return bound, owned_transport

    async def delivered_proof(self):
        bound, owned_transport = await self.binding_with_open_transport()
        await owned_transport.write(user_frame())
        return bound, owned_transport, bound.completed_delivery

    async def test_client_is_real_sdk_and_caller_options_stay_untouched(self):
        from claude_agent_sdk import ClaudeSDKClient

        await self.preflight()
        bound = self.make_binding()
        given_options = self.options()
        given_options.env = dict(AMBIENT_ENV)
        sdk_client = bound.create_client(given_options)
        owned_transport = sdk_client._custom_transport
        effective = owned_transport._options

        self.assertIs(type(sdk_client), ClaudeSDKClient)
        self.assertIs(sdk_client.options, given_options)
        # What the caller passed in is not rewritten...
        self.assertEqual(given_options.env, AMBIENT_ENV)
        # ...but the transport itself uses the pinned environment and stdio permission prompts.
        self.assertEqual(effective.env, self.env)
        self.assertIsNone(given_options.permission_prompt_tool_name)
        self.assertEqual(effective.permission_prompt_tool_name, 'stdio')
        self.assertIsNone(bound.completed_delivery)

        await self.connect(owned_transport)
        self.assertEqual(newest_capture().kwargs['env']['HOME'], self.env['HOME'])

    async def test_exact_first_user_write_yields_hash_only_proof(self):
        bound, owned_transport = await self.binding_with_open_transport()
        # Control traffic is not the user turn, so it earns no proof.
        await owned_transport.write('{"type":"control_request"}\n')
        self.assertIsNone(bound.completed_delivery)

        await owned_transport.write(user_frame())
        record = bound.completed_delivery
        expectations = [
            (record['identity']['operation_id'], 'op-native'),
            (record['native_pid'], owned_transport._process.pid),
            (record['native_birth'], 202),
            (record['wire_session_id'], 'default'),
            (record['user_frame_hash'], sha256_of(user_frame())),
            (record['dispatch_nonce'], self.channels['query']._nonce),
            (record['coverage']['provider_acceptance'], 'unknown'),
        ]
        for actual, wanted in expectations:
            self.assertEqual(actual, wanted)
        self.assertFalse(HANDLE_KEYS & record.keys())

        # Mutating the returned record must not leak back, and the prompt text never appears.
        record['identity']['attempt'] = 99
        self.assertEqual(bound.completed_delivery['identity']['attempt'], 1)
        self.assertNotIn('Exact wrapper', json.dumps(bound.completed_delivery))

    async def test_altered_wrapper_is_refused_and_closes_the_capture(self):
        bound, owned_transport = await self.binding_with_open_transport()
        with self.assertRaises(OSError):
            await owned_transport.write(user_frame('Altered wrapper'))
        self.assertIsNone(bound.completed_delivery)
        self.assertTrue(newest_capture().closed)

    async def test_send_failure_leaves_no_proof(self):
        bound, owned_transport = await self.binding_with_open_transport()
        owned_transport._process.stdin.error = OSError('synthetic send failure')
        with self.assertRaises(OSError):
            await owned_transport.write(user_frame())
        self.assertIsNone(bound.completed_delivery)

    async def test_second_factory_call_and_repeated_user_turn_keep_the_first_proof(self):
        bound, owned_transport = await self.binding_with_open_transport()
        with self.assertRaises((ValueError, OSError)):
            bound.create_client(self.options())
        await owned_transport.write(user_frame())
        original = bound.completed_delivery
        with self.assertRaises(OSError):
            await owned_transport.write(user_frame())
        self.assertEqual(bound.completed_delivery, original)

    async def test_constructor_rejects_any_argument_off_the_pins(self):
        policy = self.policy()
        off_pin = [
            dict(kind='preflight'),
            dict(environment=dict(self.env, EXTRA='value')),
            dict(query_policy=dict(policy, model='foreign')),
            dict(query_policy=dict(policy, reasoning='low')),
            dict(query_policy=dict(policy, tool_policy='pinned_skill')),
            dict(identity=dict(operation_id='other', attempt=True, input_hash='b' * 64)),
            dict(data_hash='invalid'),
        ]
        for changes in off_pin:
            with self.subTest(fields=list(changes)), self.assertRaises((ValueError, TypeError)):
                self.make_binding(**changes)

    async def test_validator_accepts_the_proof_and_rejects_each_tampered_copy(self):
        _bound, _transport, record = await self.delivered_proof()
        claimed = dict(
            kind='operation',
            identity=record['identity'],
            data_hash=DATA_HASH,
            user_prompt=WRAPPED_PROMPT,
        )
        validate = profile_module.validate_input_delivery
        self.assertEqual(validate(record, **claimed), record)

        replacements = (
            ('native_pid', True),
            ('wire_session_id', 'foreign'),
            ('user_frame_hash', FOREIGN_HASH),
            ('user_prompt_hash', FOREIGN_HASH),
            ('data_hash', FOREIGN_HASH),
            ('unexpected', 'raw-handle'),
            ('identity', dict(record['identity'], attempt=True)),
        )
        for key, value in replacements:
            forged = copy.deepcopy(record)
            forged[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(forged, **claimed)

    async def test_factory_without_preflight_fails_once_and_cannot_retry(self):
        bound = self.make_binding()
        # The factory has a single chance; failing for want of preflight spends it.
        with self.assertRaises(OSError):
            bound.create_client(self.options())
        await self.preflight()
        with self.assertRaises((ValueError, OSError)):
            bound.create_client(self.options())
        self.assertEqual(len(sdk_fixture.Capture.instances), 2)


if __name__ == '__main__':
    unittest.main()
