"""The baseline5 trial profile and the SDK's first owned write; no CLI or account is touched.

In a baseline5 trial the original skill sits inline in the prompt, so the fixture reader is the
only tool. Before binding, the profile has to refuse to run; once bound, it freezes the
environment it was given, and whatever it could not observe is reported as unknown.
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
BASELINE_POLICY = 'baseline_inline'
SKILL_READER = 'mcp__skill__skill_asset_read'
INPUT_HASH = 'b' * 64
BASELINE_IDENTITY = {'trial_id': 'baseline-owned', 'attempt': 1, 'input_hash': INPUT_HASH}
# The dispatcher starts the CLI with CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP.
WINDOWS_CREATION_FLAGS = 0x08000006
UNBOUND = 'native.*unbound'


def text_digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def check_dispatch(argv, engine, policy):
    from improvement_query_dispatch import validate_query_dispatch

    return validate_query_dispatch(
        argv,
        command_line=subprocess.list2cmdline(argv),
        executable=None,
        cwd=engine.cwd,
        creationflags=WINDOWS_CREATION_FLAGS,
        expected=policy,
    )


class TrialProfileFiveTests(unittest.TestCase):
    # Other suites build this class and call `installation`; `bind` and `handlers` come from
    # the profile4 suite. Keep all three names.
    def installation(self):
        manifest = baseline_fixture.baseline()
        manifest['assets'][0].update(content=OWNER_RULES, hash=text_digest(OWNER_RULES))
        with patch.object(legacy, 'make_manifest', return_value=manifest):
            return legacy.NativeSkillProfileTests.installation(self, 5)

    profile_four = view.TrialProfileFourTests
    bind = profile_four.bind
    handlers = profile_four.handlers
    del profile_four

    def test_unbound_profile_offers_no_options_query_or_client(self):
        unbound, engine, _manifest, _workspace = self.installation()
        with self.assertRaisesRegex(ValueError, UNBOUND):
            unbound.options(engine)
        with self.assertRaisesRegex(ValueError, UNBOUND):
            asyncio.run(unbound.before_query())
        self.assertFalse(hasattr(unbound, 'create_client'))

    def test_bound_profile_keeps_only_the_fixture_tool_and_a_frozen_environment(self):
        profile, engine, manifest, workspace = self.installation()
        binding, frozen_env = self.bind(profile)
        arguments = binding.arguments
        query_policy = arguments['query_policy']
        self.assertEqual(query_policy['tool_policy'], BASELINE_POLICY)
        self.assertEqual(query_policy['tools'], [view.F.FIXTURE])
        expected_identity = {key: workspace[key] for key in ('trial_id', 'attempt', 'input_hash')}
        self.assertEqual(arguments['identity'], expected_identity)
        self.assertEqual(arguments['data_hash'], workspace['input_hash'])

        sdk_options = profile.options(engine)
        self.assertEqual(sdk_options.allowed_tools, [view.F.FIXTURE])
        self.assertEqual(set(sdk_options.mcp_servers), {'fixture'})
        self.assertEqual(sdk_options.env, frozen_env)
        # The options keep a private copy; editing the caller's dict must not leak into them.
        frozen_env['HOME'] = 'caller mutation'
        self.assertNotEqual(sdk_options.env['HOME'], frozen_env['HOME'])
        self.assertIs(profile.create_client(sdk_options), binding)
        self.assertRaises(ValueError, self.bind, profile)
        self.assertNotIn('effective_view', manifest)

    def test_receipt_records_absent_delivery_and_never_guesses_reads_or_reasoning(self):
        from claude_agent_sdk import SystemMessage

        profile, engine, manifest, _workspace = self.installation()
        self.bind(profile)
        profile.options(engine)
        profile.observe(
            SystemMessage('init', {'tools': [view.F.FIXTURE], 'session_id': BASELINE_SESSION})
        )

        receipt = profile.installation_receipt(BASELINE_SESSION)
        self.assertEqual(receipt['version'], 5)
        self.assertEqual(set(receipt), view.BASE | {'native_input_delivery'})
        for unset in ('native_input_delivery', 'actual_reasoning'):
            self.assertIsNone(receipt[unset])
        self.assertEqual(receipt['coverage']['reasoning'], 'unknown')
        self.assertEqual(receipt['asset_revisions'][0]['observed_use'], 'unknown')
        self.assertEqual(receipt['bundle_hash'], manifest['bundle_hash'])
        for absent in ('effective_view', 'read_outcome_proofs'):
            self.assertNotIn(absent, receipt)

    @unittest.skipUnless(
        os.name == 'nt', 'query dispatch pins a Windows absolute CLI path and creation flags'
    )
    def test_real_sdk_command_line_passes_only_the_baseline_policy(self):
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        profile, engine, _manifest, _workspace = self.installation()
        binding, _env = self.bind(profile)
        sdk_options = replace(profile.options(engine), permission_prompt_tool_name='stdio')
        command = SubprocessCLITransport(prompt='', options=sdk_options)._build_command()
        query_policy = binding.arguments['query_policy']

        accepted = check_dispatch(command, engine, query_policy)
        self.assertEqual(accepted['tool_policy'], BASELINE_POLICY)
        self.assertEqual(accepted['tools'], [view.F.FIXTURE])

        # Slipping the skill reader into --allowedTools has to be rejected.
        smuggled = list(command)
        tools_at = smuggled.index('--allowedTools') + 1
        smuggled[tools_at] = f'{smuggled[tools_at]},{SKILL_READER}'
        self.assertRaises(ValueError, check_dispatch, smuggled, engine, query_policy)


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated, 'actual SDK transport requires isolated Windows driver'
)
class NativeBaselineBindingTests(unittest.IsolatedAsyncioTestCase):
    # Setup, teardown and transport helpers are taken from the native profile suite by name.
    donor = native.NativeProfileTests
    asyncSetUp = donor.asyncSetUp
    asyncTearDown = donor.asyncTearDown
    preflight = donor.preflight
    options = donor.options
    policy = donor.policy
    connect = donor.connect
    frame = donor.frame
    del donor

    def baseline_query_policy(self):
        merged = dict(self.policy())
        merged['tool_policy'] = BASELINE_POLICY
        return merged

    def make_binding(self, kind, identity, user_prompt):
        from improvement_native_profile import NativeProfileBinding

        return NativeProfileBinding(
            self.owner,
            kind=kind,
            identity=identity,
            data_hash=INPUT_HASH,
            user_prompt=user_prompt,
            environment=copy.deepcopy(self.env),
            query_policy=self.baseline_query_policy(),
        )

    async def test_first_sdk_write_records_the_trial_identity_and_nothing_more(self):
        await self.preflight()
        binding = self.make_binding(
            'trial', dict(BASELINE_IDENTITY), 'Exact wrapper \u0111\u1ed1i so\u00e1t\r\n'
        )
        transport = binding.create_client(self.options())._custom_transport
        await self.connect(transport)
        self.assertIsNone(binding.completed_delivery)
        await transport.write(self.frame())

        delivery = binding.completed_delivery
        for field, expected in (
            ('kind', 'trial'),
            ('identity', BASELINE_IDENTITY),
            ('data_hash', INPUT_HASH),
            ('user_frame_hash', text_digest(self.frame())),
        ):
            self.assertEqual(delivery[field], expected)
        # A finished write only proves delivery; acceptance and understanding remain unknown.
        for aspect in ('provider_acceptance', 'native_read_ack', 'comprehension'):
            self.assertEqual(delivery['coverage'][aspect], 'unknown')

    async def test_an_operation_may_not_use_the_baseline_trial_policy(self):
        await self.preflight()
        operation_identity = dict(
            operation_id='op-native',
            attempt=1,
            role='improver',
            purpose='improve_propose',
            input_hash=INPUT_HASH,
        )
        with self.assertRaisesRegex(ValueError, 'native_profile_query_policy_drift'):
            self.make_binding('operation', operation_identity, 'Exact wrapper')


if __name__ == '__main__':
    unittest.main()
