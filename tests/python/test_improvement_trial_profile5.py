"""The owned baseline5 trial profile and the SDK's own first write, with no CLI or account call.

A baseline5 trial runs the original skill inline, so its only tool is the fixture reader. The
profile must refuse to run before it is bound, freeze the environment it was bound with, and
record what it could not observe as unknown instead of guessing.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
from dataclasses import replace
import hashlib
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from improvement_store import _hash
import test_improvement_manifest5 as baseline_fixture
import test_improvement_native_skill_reads as legacy
import test_improvement_trial_profile4 as view
import test_improvement_native_profile as native

OWNER_RULES = 'Retain exact authorized owner rules. Café 日本語.\n'
BASELINE_SESSION = 'engineering-baseline-session'
IDENTITY_FIELDS = ('trial_id', 'attempt', 'input_hash')
# CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, as the dispatcher launches it.
WINDOWS_CREATION_FLAGS = 0x08000006
INPUT_HASH = 'b' * 64
BASELINE_IDENTITY = {'trial_id': 'baseline-owned', 'attempt': 1, 'input_hash': INPUT_HASH}


def _sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


class TrialProfileFiveTests(unittest.TestCase):
    # Shared with profile4 and other files: keep `installation`, `bind` and `handlers`.
    def installation(self):
        manifest = baseline_fixture.baseline()
        manifest['assets'][0].update(content=OWNER_RULES, hash=_sha256(OWNER_RULES))
        with patch.object(legacy, 'make_manifest', return_value=manifest):
            return legacy.NativeSkillProfileTests.installation(self, 5)

    bind = view.TrialProfileFourTests.bind
    handlers = view.TrialProfileFourTests.handlers

    def _validate_dispatch(self, argv, engine, policy):
        from improvement_query_dispatch import validate_query_dispatch

        return validate_query_dispatch(
            argv,
            command_line=subprocess.list2cmdline(argv),
            executable=None,
            cwd=engine.cwd,
            creationflags=WINDOWS_CREATION_FLAGS,
            expected=policy,
        )

    def test_five_cannot_select_ambient_sdk_options_or_start_before_owned_binding(self):
        profile, engine, _, _ = self.installation()
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            profile.options(engine)
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            asyncio.run(profile.before_query())
        self.assertFalse(hasattr(profile, 'create_client'))

    def test_five_owned_factory_keeps_fixture_only_inventory_and_exact_frozen_environment(self):
        profile, engine, manifest, workspace = self.installation()
        binding, bound_env = self.bind(profile)
        policy = binding.arguments['query_policy']
        self.assertEqual(policy['tool_policy'], 'baseline_inline')
        self.assertEqual(policy['tools'], [view.F.FIXTURE])
        self.assertEqual(
            binding.arguments['identity'], {field: workspace[field] for field in IDENTITY_FIELDS}
        )
        self.assertEqual(binding.arguments['data_hash'], workspace['input_hash'])

        options = profile.options(engine)
        self.assertEqual(options.allowed_tools, [view.F.FIXTURE])
        self.assertEqual(set(options.mcp_servers), {'fixture'})
        self.assertEqual(options.env, bound_env)
        # The options hold their own copy; a caller editing its dict cannot reach inside.
        bound_env['HOME'] = 'caller mutation'
        self.assertNotEqual(options.env['HOME'], bound_env['HOME'])
        self.assertIs(profile.create_client(options), binding)
        with self.assertRaises(ValueError):
            self.bind(profile)
        self.assertNotIn('effective_view', manifest)

    def test_five_receipt_binds_missing_delivery_as_none_without_inventing_asset_read_or_reasoning(
        self,
    ):
        from claude_agent_sdk import SystemMessage

        profile, engine, manifest, _ = self.installation()
        self.bind(profile)
        profile.options(engine)
        init = SystemMessage('init', {'tools': [view.F.FIXTURE], 'session_id': BASELINE_SESSION})
        profile.observe(init)

        receipt = profile.installation_receipt(BASELINE_SESSION)
        self.assertEqual(receipt['version'], 5)
        self.assertEqual(set(receipt), view.BASE | {'native_input_delivery'})
        self.assertIsNone(receipt['native_input_delivery'])
        self.assertIsNone(receipt['actual_reasoning'])
        self.assertEqual(receipt['coverage']['reasoning'], 'unknown')
        self.assertEqual(receipt['asset_revisions'][0]['observed_use'], 'unknown')
        self.assertEqual(receipt['bundle_hash'], manifest['bundle_hash'])
        self.assertNotIn('effective_view', receipt)
        self.assertNotIn('read_outcome_proofs', receipt)

    @unittest.skipUnless(
        os.name == 'nt', 'query dispatch pins a Windows absolute CLI path and creation flags'
    )
    def test_actual_sdk_command_accepts_only_declared_baseline_policy_and_fixture_tool(self):
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        profile, engine, _, _ = self.installation()
        binding, _ = self.bind(profile)
        options = replace(profile.options(engine), permission_prompt_tool_name='stdio')
        argv = SubprocessCLITransport(prompt='', options=options)._build_command()
        policy = binding.arguments['query_policy']

        accepted = self._validate_dispatch(argv, engine, policy)
        self.assertEqual(accepted['tool_policy'], 'baseline_inline')
        self.assertEqual(accepted['tools'], [view.F.FIXTURE])

        # Smuggling the skill reader onto the command line must be refused.
        widened = list(argv)
        widened[widened.index('--allowedTools') + 1] += ',mcp__skill__skill_asset_read'
        with self.assertRaises(ValueError):
            self._validate_dispatch(widened, engine, policy)


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated, 'actual SDK transport requires isolated Windows driver'
)
class NativeBaselineBindingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = native.NativeProfileTests.asyncSetUp
    asyncTearDown = native.NativeProfileTests.asyncTearDown
    preflight = native.NativeProfileTests.preflight
    options = native.NativeProfileTests.options
    policy = native.NativeProfileTests.policy
    connect = native.NativeProfileTests.connect
    frame = native.NativeProfileTests.frame

    def _baseline_policy(self):
        return {**self.policy(), 'tool_policy': 'baseline_inline'}

    def _baseline_binding(self):
        from improvement_native_profile import NativeProfileBinding

        return NativeProfileBinding(
            self.owner,
            kind='trial',
            identity=dict(BASELINE_IDENTITY),
            data_hash=INPUT_HASH,
            user_prompt='Exact wrapper \u0111\u1ed1i so\u00e1t\r\n',
            environment=copy.deepcopy(self.env),
            query_policy=self._baseline_policy(),
        )

    async def test_actual_owned_sdk_original_write_binds_baseline_trial_identity_and_unknown_provider(
        self,
    ):
        await self.preflight()
        binding = self._baseline_binding()
        client = binding.create_client(self.options())
        await self.connect(client._custom_transport)
        self.assertIsNone(binding.completed_delivery)
        await client._custom_transport.write(self.frame())

        delivery = binding.completed_delivery
        self.assertEqual(delivery['kind'], 'trial')
        self.assertEqual(delivery['identity'], BASELINE_IDENTITY)
        self.assertEqual(delivery['data_hash'], INPUT_HASH)
        self.assertEqual(delivery['user_frame_hash'], _sha256(self.frame()))
        # Writing the frame proves delivery only; acceptance and understanding stay unknown.
        for aspect in ('provider_acceptance', 'native_read_ack', 'comprehension'):
            self.assertEqual(delivery['coverage'][aspect], 'unknown')

    async def test_operation_cannot_select_the_baseline_trial_policy(self):
        from improvement_native_profile import NativeProfileBinding

        await self.preflight()
        operation_identity = {
            'operation_id': 'op-native',
            'attempt': 1,
            'role': 'improver',
            'purpose': 'improve_propose',
            'input_hash': INPUT_HASH,
        }
        with self.assertRaisesRegex(ValueError, 'native_profile_query_policy_drift'):
            NativeProfileBinding(
                self.owner,
                kind='operation',
                identity=operation_identity,
                data_hash=INPUT_HASH,
                user_prompt='Exact wrapper',
                environment=copy.deepcopy(self.env),
                query_policy=self._baseline_policy(),
            )


if __name__ == '__main__':
    unittest.main()
