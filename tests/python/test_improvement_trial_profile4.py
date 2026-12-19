"""Version 4 trial profile: real options and handlers, bound to a fake native runtime.

Nothing here starts the native CLI. The fake binding below stands in for the real
native owner, which has its own tests; this file only checks how a profile hands its
policy, environment and prompt to that binding and what the receipt records afterwards.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import json
import unittest
from unittest.mock import patch

from improvement_claude import TrialProfile
from improvement_native_protocol import _ENV_FIXED, _ENV_PATHS
from improvement_read_outcome_proof import correlate_read_outcomes
from improvement_store import _hash, _json
import test_improvement_native_skill_reads as native_reads
import test_improvement_read_outcome_broker as F

# Receipt keys shared by every profile version; newer versions add to this set.
BASE = {
    'version',
    'trial_id',
    'attempt',
    'session_id',
    'input_hash',
    'effective_hash',
    'bundle_hash',
    'contract_hash',
    'public_contract_hash',
    'engine_config_hash',
    'grant_hash',
    'capability_hash',
    'baseline_context_hash',
    'expected_system_prompt_hash',
    'system_prompt_hash',
    'tool_inventory_hash',
    'observed_tool_inventory_hash',
    'fixture_inventory_hash',
    'asset_revisions',
    'requested',
    'actual_models',
    'actual_reasoning',
    'coverage',
}
BROKER_EVENT = 'trial_read_broker_observation'
USER_TASK = 'Exact user task\r\n日本語'
SESSION = 'session-a'


class EngineeringBinding:
    """Fake of NativeProfileBinding: records what the profile passes in, starts nothing."""

    instances = []

    def __init__(self, runtime, **kwargs):
        if runtime == 'reject':
            raise ValueError('engineering_binding_rejected')
        self.runtime = runtime
        self.arguments = copy.deepcopy(kwargs)
        self.delivery = None
        self.clients = []
        type(self).instances.append(self)

    def create_client(self, options):
        self.clients.append(options)
        return self

    @property
    def completed_delivery(self):
        return copy.deepcopy(self.delivery)


def _first_event(events, kind):
    return next(event for event in events if event['type'] == kind)


def _tool_call(tool, manifest):
    """Return (handler name, arguments) for a read of the skill or of the fixture."""
    if tool == F.SKILL:
        return 'skill_asset_read', F.skill_args(manifest)
    return 'fixture_read', F.fixture_args()


class TrialProfileFourTests(unittest.TestCase):
    # installation, bind and handlers are borrowed by the version 5 tests, so they
    # must only rely on module-level helpers, never on other methods of this class.
    def installation(self, version=4):
        with patch.object(native_reads, 'make_manifest', side_effect=lambda: F.manifest(2)):
            return native_reads.NativeSkillProfileTests.installation(self, version)

    def bind(self, profile, **changes):
        environment = dict.fromkeys(_ENV_PATHS, 'engineering-private-path')
        environment.update(_ENV_FIXED)
        arguments = {'environment': environment, 'user_prompt': USER_TASK}
        arguments.update(changes)
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringBinding):
            profile.bind_native_runtime(object(), **arguments)
        return EngineeringBinding.instances[-1], environment

    def handlers(self, profile, engine):
        return native_reads.NativeSkillProfileTests.handlers(self, profile, engine)

    def test_unbound_v4_profile_has_no_options_start_or_client_factory(self):
        profile, engine, _, _ = self.installation()
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            profile.options(engine)
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            asyncio.run(profile.before_query())
        self.assertFalse(hasattr(profile, 'create_client'))

    def test_bound_v4_profile_passes_exact_policy_and_copies_environment(self):
        profile, engine, manifest, workspace = self.installation()
        fake_binding, environment = self.bind(profile)
        pinned = profile.pin
        query_policy = {
            'version': 2,
            'cli_path': pinned['cli_path'],
            'model': pinned['model'],
            'reasoning': pinned['reasoning'],
            'prompt_hash': hashlib.sha256(profile.system_prompt.encode()).hexdigest(),
            'cwd': workspace['path'],
            'tools': [F.FIXTURE, F.SKILL],
            'tool_policy': 'pinned_skill',
        }
        identity = {key: workspace[key] for key in ('trial_id', 'attempt', 'input_hash')}
        self.assertEqual(
            fake_binding.arguments,
            {
                'kind': 'trial',
                'identity': identity,
                'data_hash': workspace['input_hash'],
                'user_prompt': USER_TASK,
                'environment': environment,
                'query_policy': query_policy,
            },
        )
        # Changing the caller's dict afterwards must not leak into the binding.
        environment['HOME'] = 'caller mutation'
        sdk_options, _ = self.handlers(profile, engine)
        self.assertEqual(sdk_options.env, fake_binding.arguments['environment'])
        self.assertEqual(sdk_options.allowed_tools, [F.FIXTURE, F.SKILL])
        self.assertEqual(set(sdk_options.mcp_servers), {'fixture', 'skill'})
        self.assertIs(profile.create_client(sdk_options), fake_binding)
        # Nor may changing the options we were handed.
        sdk_options.env['HOME'] = 'return mutation'
        self.assertEqual(profile.options(engine).env, fake_binding.arguments['environment'])

    def test_only_v4_profiles_bind_and_only_once(self):
        profile, _, _, _ = self.installation()
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringBinding):
            with self.assertRaises(ValueError):
                profile.bind_native_runtime('reject', environment={}, user_prompt='x')
        self.assertFalse(hasattr(profile, 'create_client'))
        self.bind(profile)
        with self.assertRaises(ValueError):
            self.bind(profile)
        for older in (1, 2, 3):
            legacy_profile, _, _, _ = self.installation(older)
            with self.subTest(version=older), self.assertRaises(ValueError):
                self.bind(legacy_profile)
            self.assertFalse(hasattr(legacy_profile, 'create_client'))

    def test_v4_read_handlers_return_canonical_envelopes_and_log_fixture_hits(self):
        profile, engine, manifest, _ = self.installation()
        self.bind(profile)
        _, tool_handlers = self.handlers(profile, engine)
        reads = [
            ('skill_asset_read', F.skill_args(manifest), F.SKILL_CONTENT),
            ('fixture_read', F.fixture_args(), F.FIXTURE_CONTENT),
        ]
        for handler_name, call_args, expected_content in reads:
            reply = asyncio.run(tool_handlers[handler_name](call_args))
            text = reply['content'][0]['text']
            envelope = json.loads(text)
            self.assertEqual(text, _json(envelope))
            self.assertEqual(set(envelope), F.ENVELOPE_FIELDS)
            self.assertEqual(envelope['result']['content'], expected_content)
            self.assertIs(reply['is_error'], False)
        self.assertEqual(profile.broker.events[-1]['status'], 'fixture_hit')
        refused = asyncio.run(tool_handlers['fixture_read']({'path': 'foreign'}))
        self.assertIs(refused['is_error'], True)
        self.assertEqual(json.loads(refused['content'][0]['text'])['result'], F.MISS)
        self.assertEqual(profile.broker.events[-1]['status'], 'fixture_miss')

    def _run_one_read_session(self, *, flag=None, early=False, tool=F.SKILL):
        """Drive one full session with a single read and return everything it produced.

        early=True calls the handler before the native init message arrives, so the
        broker has to hold the read until init binds it.
        """
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            ToolUseBlock,
            ToolResultBlock,
            UserMessage,
        )

        profile, engine, manifest, workspace = self.installation()
        fake_binding, _ = self.bind(profile)
        _, tool_handlers = self.handlers(profile, engine)
        handler_name, call_args = _tool_call(tool, manifest)

        def call_handler():
            return asyncio.run(tool_handlers[handler_name](call_args))

        events = []
        if early:
            reply = call_handler()
            receipt_so_far = profile.installation_receipt(SESSION)
            self.assertEqual(receipt_so_far['read_outcome_proofs'], [])
            self.assertEqual(receipt_so_far['asset_revisions'][0]['observed_use'], 'unknown')
        init = SystemMessage('init', {'tools': [F.FIXTURE, F.SKILL], 'session_id': SESSION})
        events.extend(profile.observe(init))
        if early:
            self.assertEqual([event['type'] for event in events], ['native_system', BROKER_EVENT])
        use = ToolUseBlock('read-a', tool, call_args)
        events.extend(
            profile.observe(AssistantMessage([use], model=profile.pin['model'], session_id=SESSION))
        )
        if not early:
            reply = call_handler()
        result_block = ToolResultBlock('read-a', copy.deepcopy(reply['content']), flag)
        delivered = profile.observe(UserMessage([result_block]))
        if not early:
            self.assertEqual([event['type'] for event in delivered], [BROKER_EVENT, 'tool_result'])
        events.extend(delivered)
        fake_binding.delivery = {'version': 1, 'engineering_only': 'completed-write-snapshot'}
        events.extend(
            profile.observe(
                ResultMessage('success', 0, 0, False, 1, SESSION, result='Exact final\r\n')
            )
        )
        receipt = _first_event(events, 'installation_receipt')['receipt']
        return profile, manifest, workspace, events, receipt, fake_binding

    def test_read_made_before_init_is_held_until_init_and_keeps_raw_none_flag(self):
        _, manifest, workspace, events, receipt, _ = self._run_one_read_session(early=True)
        proof = correlate_read_outcomes(manifest, workspace, events)
        self.assertEqual(proof['verdict'], 'pass')
        self.assertEqual(receipt['read_outcome_proofs'], proof['proofs'])
        self.assertIs(_first_event(events, 'tool_result')['native_is_error'], None)

    def test_v4_receipt_keys_proofs_and_delivery_snapshot_are_independent_copies(self):
        profile, _, _, events, receipt, fake_binding = self._run_one_read_session()
        self.assertEqual(
            set(receipt), BASE | {'effective_view', 'read_outcome_proofs', 'native_input_delivery'}
        )
        self.assertEqual(receipt['version'], 4)
        self.assertNotIn('asset_read_proofs', receipt)
        self.assertEqual(receipt['asset_revisions'][0]['observed_use'], 'observed')
        self.assertIsNone(receipt['actual_reasoning'])
        self.assertEqual(receipt['coverage']['reasoning'], 'unknown')
        self.assertEqual(receipt['native_input_delivery'], fake_binding.delivery)
        # The receipt is a copy: emptying it must not touch the profile's own record.
        receipt['native_input_delivery'].clear()
        receipt['read_outcome_proofs'].clear()
        fresh = profile.installation_receipt(SESSION)
        self.assertEqual(fresh['native_input_delivery'], fake_binding.delivery)
        self.assertEqual(len(fresh['read_outcome_proofs']), 1)
        self.assertIsNone(_first_event(events, 'usage')['usage'])

    def test_native_error_flag_survives_and_fixture_reads_leave_skill_unobserved(self):
        for native_flag in (False, True):
            _, _, _, events, receipt, _ = self._run_one_read_session(flag=native_flag)
            tool_result = _first_event(events, 'tool_result')
            self.assertIs(tool_result['is_error'], native_flag)
            self.assertIs(tool_result['native_is_error'], native_flag)
            self.assertEqual(
                receipt['asset_revisions'][0]['observed_use'],
                'unknown' if native_flag else 'observed',
            )
        _, _, _, _, receipt, _ = self._run_one_read_session(tool=F.FIXTURE)
        self.assertEqual(receipt['asset_revisions'][0]['observed_use'], 'unknown')

    def test_v1_to_v3_profiles_keep_their_old_receipts_tools_and_empty_env(self):
        for older in (1, 2, 3):
            profile, engine, _, _ = self.installation(older)
            sdk_options, _ = self.handlers(profile, engine)
            self.assertFalse(hasattr(profile, 'create_client'))
            self.assertEqual(sdk_options.env, {})
            receipt_keys = set(BASE)
            if older > 1:
                receipt_keys.add('effective_view')
            if older == 3:
                receipt_keys.add('asset_read_proofs')
            self.assertEqual(set(profile.installation_receipt(SESSION)), receipt_keys)
            tools = [F.FIXTURE, F.SKILL] if older == 3 else [F.FIXTURE]
            self.assertEqual(sdk_options.allowed_tools, tools)


if __name__ == '__main__':
    unittest.main()
