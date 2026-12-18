"""TrialProfile4, its options and handlers with an engineering binding; no native call."""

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
import test_improvement_native_skill_reads as L
import test_improvement_read_outcome_broker as F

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
HOST = 'trial_read_broker_observation'


class EngineeringBinding:
    """Covers only the profile-to-binding seam; the root tests exercise the real native owner."""

    instances = []

    def __init__(self, runtime, **kwargs):
        if runtime == 'reject':
            raise ValueError('engineering_binding_rejected')
        self.runtime, self.arguments = runtime, copy.deepcopy(kwargs)
        self.delivery = None
        self.clients = []
        self.__class__.instances.append(self)

    def create_client(self, options):
        self.clients.append(options)
        return self

    @property
    def completed_delivery(self):
        return copy.deepcopy(self.delivery)


class TrialProfileFourTests(unittest.TestCase):
    def installation(self, version=4):
        with patch.object(L, 'make_manifest', side_effect=lambda: F.manifest(2)):
            return L.NativeSkillProfileTests.installation(self, version)

    def bind(self, profile, **changes):
        surroundings = {**dict.fromkeys(_ENV_PATHS, 'engineering-private-path'), **_ENV_FIXED}
        kw_args = {'environment': surroundings, 'user_prompt': 'Exact user task\r\n日本語'}
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringBinding):
            profile.bind_native_runtime(object(), **{**kw_args, **changes})
        return EngineeringBinding.instances[-1], surroundings

    def handlers(self, profile, engine):
        return L.NativeSkillProfileTests.handlers(self, profile, engine)

    def test_four_installation_refuses_legacy_options_and_start_without_binding(self):
        profile, engine, _, _ = self.installation()
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            profile.options(engine)
        with self.assertRaisesRegex(ValueError, 'native.*unbound'):
            asyncio.run(profile.before_query())
        self.assertFalse(hasattr(profile, 'create_client'))

    def test_binding_policy_environment_identity_and_factory_are_exact_and_defensive(self):
        profile, engine, listing, sandbox = self.installation()
        binding, surroundings = self.bind(profile)
        wanted = {
            'version': 2,
            'cli_path': profile.pin['cli_path'],
            'model': profile.pin['model'],
            'reasoning': profile.pin['reasoning'],
            'prompt_hash': hashlib.sha256(profile.system_prompt.encode()).hexdigest(),
            'cwd': sandbox['path'],
            'tools': [F.FIXTURE, F.SKILL],
            'tool_policy': 'pinned_skill',
        }
        self.assertEqual(
            binding.arguments,
            {
                'kind': 'trial',
                'identity': {key: sandbox[key] for key in ('trial_id', 'attempt', 'input_hash')},
                'data_hash': sandbox['input_hash'],
                'user_prompt': 'Exact user task\r\n日本語',
                'environment': surroundings,
                'query_policy': wanted,
            },
        )
        surroundings['HOME'] = 'caller mutation'
        settings, _ = self.handlers(profile, engine)
        self.assertEqual(settings.env, binding.arguments['environment'])
        self.assertEqual(settings.allowed_tools, [F.FIXTURE, F.SKILL])
        self.assertEqual(set(settings.mcp_servers), {'fixture', 'skill'})
        self.assertIs(profile.create_client(settings), binding)
        settings.env['HOME'] = 'return mutation'
        self.assertEqual(profile.options(engine).env, binding.arguments['environment'])

    def test_binding_lifecycle_is_four_installed_once_and_before_options_or_start(self):
        profile, _, _, _ = self.installation()
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringBinding):
            with self.assertRaises(ValueError):
                profile.bind_native_runtime('reject', environment={}, user_prompt='x')
        self.assertFalse(hasattr(profile, 'create_client'))
        self.bind(profile)
        with self.assertRaises(ValueError):
            self.bind(profile)
        for version in (1, 2, 3):
            legacy, _, _, _ = self.installation(version)
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.bind(legacy)
            self.assertFalse(hasattr(legacy, 'create_client'))

    def test_four_handlers_emit_exact_envelopes_and_actual_fixture_source_events(self):
        profile, engine, listing, _ = self.installation()
        self.bind(profile)
        _, responders = self.handlers(profile, engine)
        for name, pos_args, content in (
            ('skill_asset_read', F.skill_args(listing), F.SKILL_CONTENT),
            ('fixture_read', F.fixture_args(), F.FIXTURE_CONTENT),
        ):
            reply = asyncio.run(responders[name](pos_args))
            val = json.loads(reply['content'][0]['text'])
            self.assertEqual(reply['content'][0]['text'], _json(val))
            self.assertEqual(set(val), F.ENVELOPE_FIELDS)
            self.assertEqual(val['result']['content'], content)
            self.assertIs(reply['is_error'], False)
        self.assertEqual(profile.broker.events[-1]['status'], 'fixture_hit')
        denied = asyncio.run(responders['fixture_read']({'path': 'foreign'}))
        self.assertIs(denied['is_error'], True)
        self.assertEqual(json.loads(denied['content'][0]['text'])['result'], F.MISS)
        self.assertEqual(profile.broker.events[-1]['status'], 'fixture_miss')

    def complete(self, *, flag=None, early=False, tool=F.SKILL):
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            ToolUseBlock,
            ToolResultBlock,
            UserMessage,
        )

        profile, engine, listing, sandbox = self.installation()
        binding, _ = self.bind(profile)
        _, responders = self.handlers(profile, engine)
        pos_args = F.skill_args(listing) if tool == F.SKILL else F.fixture_args()
        name = 'skill_asset_read' if tool == F.SKILL else 'fixture_read'
        occurrences = []
        if early:
            reply = asyncio.run(responders[name](pos_args))
            queued = profile.installation_receipt('session-a')
            self.assertEqual(queued['read_outcome_proofs'], [])
            self.assertEqual(queued['asset_revisions'][0]['observed_use'], 'unknown')
        occurrences += profile.observe(
            SystemMessage('init', {'tools': [F.FIXTURE, F.SKILL], 'session_id': 'session-a'})
        )
        if early:
            self.assertEqual([event['type'] for event in occurrences], ['native_system', HOST])
        occurrences += profile.observe(
            AssistantMessage(
                [ToolUseBlock('read-a', tool, pos_args)],
                model=profile.pin['model'],
                session_id='session-a',
            )
        )
        if not early:
            reply = asyncio.run(responders[name](pos_args))
        delivered = profile.observe(
            UserMessage([ToolResultBlock('read-a', copy.deepcopy(reply['content']), flag)])
        )
        if not early:
            self.assertEqual([event['type'] for event in delivered], [HOST, 'tool_result'])
        occurrences += delivered
        binding.delivery = {'version': 1, 'engineering_only': 'completed-write-snapshot'}
        occurrences += profile.observe(
            ResultMessage('success', 0, 0, False, 1, 'session-a', result='Exact final\r\n')
        )
        voucher = next(
            event['receipt'] for event in occurrences if event['type'] == 'installation_receipt'
        )
        return profile, listing, sandbox, occurrences, voucher, binding

    def test_before_init_handler_is_bound_only_after_actual_init_then_exact_raw_none_delivery(self):
        _, listing, sandbox, occurrences, voucher, _ = self.complete(early=True)
        evidence = correlate_read_outcomes(listing, sandbox, occurrences)
        self.assertEqual(evidence['verdict'], 'pass')
        self.assertEqual(voucher['read_outcome_proofs'], evidence['proofs'])
        self.assertIs(
            next(event for event in occurrences if event['type'] == 'tool_result')[
                'native_is_error'
            ],
            None,
        )

    def test_receipt4_exact_keys_read_proofs_input_snapshot_and_reasoning_remain_separate(self):
        profile, _, _, occurrences, voucher, binding = self.complete()
        self.assertEqual(
            set(voucher), BASE | {'effective_view', 'read_outcome_proofs', 'native_input_delivery'}
        )
        self.assertEqual(voucher['version'], 4)
        self.assertNotIn('asset_read_proofs', voucher)
        self.assertEqual(voucher['asset_revisions'][0]['observed_use'], 'observed')
        self.assertIsNone(voucher['actual_reasoning'])
        self.assertEqual(voucher['coverage']['reasoning'], 'unknown')
        self.assertEqual(voucher['native_input_delivery'], binding.delivery)
        voucher['native_input_delivery'].clear()
        voucher['read_outcome_proofs'].clear()
        anew = profile.installation_receipt('session-a')
        self.assertEqual(anew['native_input_delivery'], binding.delivery)
        self.assertEqual(len(anew['read_outcome_proofs']), 1)
        self.assertIsNone(next(event for event in occurrences if event['type'] == 'usage')['usage'])

    def test_actual_native_error_is_preserved_and_fixture_read_never_marks_skill_observed(self):
        for marker in (False, True):
            _, _, _, occurrences, voucher, _ = self.complete(flag=marker)
            outcome = next(event for event in occurrences if event['type'] == 'tool_result')
            self.assertIs(outcome['is_error'], marker)
            self.assertIs(outcome['native_is_error'], marker)
            self.assertEqual(
                voucher['asset_revisions'][0]['observed_use'], 'unknown' if marker else 'observed'
            )
        _, _, _, _, voucher, _ = self.complete(tool=F.FIXTURE)
        self.assertEqual(voucher['asset_revisions'][0]['observed_use'], 'unknown')

    def test_old_receipt_sets_tools_environment_and_missing_factory_stay_exact(self):
        for version in (1, 2, 3):
            profile, engine, _, _ = self.installation(version)
            settings, _ = self.handlers(profile, engine)
            self.assertFalse(hasattr(profile, 'create_client'))
            self.assertEqual(settings.env, {})
            wanted = (
                BASE
                | ({'effective_view'} if version > 1 else set())
                | ({'asset_read_proofs'} if version == 3 else set())
            )
            self.assertEqual(set(profile.installation_receipt('session-a')), wanted)
            self.assertEqual(
                settings.allowed_tools, [F.FIXTURE, F.SKILL] if version == 3 else [F.FIXTURE]
            )


if __name__ == '__main__':
    unittest.main()
