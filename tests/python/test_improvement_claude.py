"""The Claude trial profile: its own engine options and raw result observations, with nothing
carried over from how the chat engine normally behaves.

Two suites borrow `ProfileTests.setUp`, `profile` and `engine` one by one, so those three stay
self-contained and keep their signatures.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

TEST_ROOT = Path(tempfile.mkdtemp(prefix='improvement-claude-'))
# Every state folder points into the scratch tree before any server module is imported.
SCRATCH_LOCATIONS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
)
for variable, folder in SCRATCH_LOCATIONS:
    os.environ[variable] = str(TEST_ROOT / folder)

IC = None
if importlib.util.find_spec('improvement_claude'):
    import improvement_claude as IC

MODEL = 'claude-opus-5-5'
OWNER_RULES = 'Exact owner rules\r\n'
SKILL_TEXT = 'Exact skill\r\n'
SKILL_PATH = 'skills/report/SKILL.md'
# Option lists that must come out empty so no chat plugin, skill or setting leaks into a trial.
EMPTY_OPTION_LISTS = ('tools', 'skills', 'setting_sources', 'plugins', 'add_dirs')
RUNTIME_DRIFTS = (
    ('cli_hash', 'c' * 64),
    ('cli_version', '999'),
    ('sdk_version', '999'),
    ('profile_hash', 'c' * 64),
    ('platform', 'unverified-os'),
)
QUALIFICATION_FIELDS = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')


def text_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def first_of(events, kind):
    return next(event for event in events if event['type'] == kind)


def has_event(events, kind):
    return any(event['type'] == kind for event in events)


def installation_manifest(pin, grant_hash):
    """A complete trial manifest: public contract, owner rules, one skill revision, one case."""
    import improvement_sandbox as SB

    artifact_check = {
        'id': 'artifact',
        'category': 'mandatory',
        'critical': True,
        'description': 'Return a text artifact.',
        'kind': 'file_exists',
        'config': {'path': 'result.txt'},
    }
    accuracy_check = {
        'id': 'accuracy',
        'category': 'business',
        'critical': True,
        'description': 'Accurately reflect the authorized input.',
        'kind': 'independent_check',
    }
    public = {
        'version': 1,
        'objective': 'Return accurate source content.',
        'output': {'kind': 'text', 'path': 'result.txt', 'media_type': 'text/plain'},
        'criteria': [artifact_check, accuracy_check],
    }
    skill = {
        'id': 'revision-a',
        'path': SKILL_PATH,
        'content': SKILL_TEXT,
        'hash': text_hash(SKILL_TEXT),
    }
    return {
        'version': 1,
        'brain_id': 'brain-a',
        'bundle_hash': text_hash('bundle'),
        'engine_config_hash': SB._hash(pin),
        'contract_hash': text_hash('private-contract'),
        'grant_hash': grant_hash,
        'public_contract': {'content': public, 'hash': SB._hash(public)},
        'baseline_context': {
            'content': OWNER_RULES,
            'hash': text_hash(OWNER_RULES),
            'coverage': 'complete',
        },
        'assets': [skill],
        'case': {'id': 'case-a', 'task': 'Return source content', 'fixtures': []},
        'learning_origin': 'trial',
    }


def scripted_client(messages=(), connect_error=None, log=None, prompts=None):
    """Stand-in for `ClaudeSDKClient` that replays `messages` and notes each call it gets."""

    def note(step):
        if log is not None:
            log.append(step)

    class ScriptedClient:
        def __init__(self, options):
            self.options = options

        async def connect(self):
            if connect_error is not None:
                raise connect_error
            note('connected')

        async def query(self, prompt):
            if prompts is not None:
                prompts.append(prompt)
            note('query')

        async def receive_response(self):
            for message in messages:
                yield message

        async def disconnect(self):
            note('disconnected')

    return ScriptedClient


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IC, 'improvement_claude is missing from the server')
        from improvement_sandbox import FixtureBroker

        self.broker = FixtureBroker([], hashlib.sha256(b'grant').hexdigest())
        self.pin = {
            'provider': 'anthropic-cli',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': str(TEST_ROOT / 'claude'),
            'sdk_version': '0.2.116',
        }

    def profile(self, before_query=None):
        return IC.TrialProfile(
            self.pin, self.broker, 'Exact owner instructions\r\n', before_query=before_query
        )

    def engine(self, profile):
        from claude_sdk_engine import ClaudeSDK

        # Chat-style settings the trial profile has to override.
        engine = ClaudeSDK(system_prompt='ambient preset', cwd=str(TEST_ROOT), model='wrong-model')
        engine.trial_profile = profile
        engine.allowed_tools = ['Bash', 'mcp__naota']
        engine.mcp_config = 'production-mcp.json'
        engine.effort = 'low'
        return engine

    def installation(self):
        from improvement_sandbox import TrialWorkspace
        import improvement_sandbox as SB

        self.assertTrue(
            hasattr(SB, 'trial_system_prompt'), 'improvement_sandbox has no trial_system_prompt'
        )
        self.assertTrue(
            hasattr(IC.TrialProfile, 'bind_installation'), 'TrialProfile has no bind_installation'
        )
        manifest = installation_manifest(self.pin, self.broker.grant_hash)
        workspace = Path(tempfile.mkdtemp(prefix='install-', dir=TEST_ROOT))
        receipt = TrialWorkspace(workspace).prepare('trial-install', 1, manifest)
        profile = IC.TrialProfile(self.pin, self.broker, SB.trial_system_prompt(manifest))
        profile.bind_installation(manifest, receipt, text_hash('verified-capability'))
        engine = self.engine(profile)
        engine.cwd = receipt['path']
        return profile, engine, manifest, receipt

    def collect(self, profile, client, *extra_patches):
        """Run one pinned query on a ready engine with the SDK client swapped out."""

        async def drive():
            engine = self.engine(profile)
            with ExitStack() as stack:
                stack.enter_context(patch.object(engine, 'is_available', return_value=True))
                stack.enter_context(patch('claude_agent_sdk.ClaudeSDKClient', client))
                stack.enter_context(
                    patch('claude_token_gate.xep_hang', new=AsyncMock(return_value=''))
                )
                for extra in extra_patches:
                    stack.enter_context(extra)
                return [event async for event in engine.query('Pinned task')]

        return asyncio.run(drive())

    # Installation binding

    def test_receipt_separates_selected_assets_from_observed_use(self):
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

        profile, engine, manifest, workspace = self.installation()
        options = engine._options()
        inventory = {'tools': ['mcp__fixture__fixture_read'], 'session_id': 'session'}
        profile.observe(SystemMessage('init', inventory))
        profile.observe(AssistantMessage([TextBlock('I used revision-a perfectly')], model=MODEL))
        events = profile.observe(
            ResultMessage('success', 0, 0, False, 1, 'session', result='Exact output\r\n')
        )
        receipt = first_of(events, 'installation_receipt')['receipt']
        self.assertEqual(receipt['input_hash'], workspace['input_hash'])
        self.assertEqual(receipt['public_contract_hash'], manifest['public_contract']['hash'])
        self.assertEqual(receipt['system_prompt_hash'], text_hash(options.system_prompt))
        # The model claiming it used the skill is not evidence: use stays unknown.
        expected_asset = {
            'id': 'revision-a',
            'path': SKILL_PATH,
            'hash': manifest['assets'][0]['hash'],
            'available': True,
            'selected': True,
            'observed_use': 'unknown',
        }
        self.assertEqual(receipt['asset_revisions'], [expected_asset])
        self.assertEqual(receipt['coverage']['tool_inventory'], 'observed')
        self.assertEqual(receipt['coverage']['model'], 'observed')
        self.assertEqual(receipt['coverage']['reasoning'], 'unknown')
        self.assertIsNone(receipt['actual_reasoning'])

    def test_no_inventory_means_unknown_and_an_extra_tool_is_refused(self):
        from claude_agent_sdk import ResultMessage, SystemMessage

        profile, engine, _manifest, _workspace = self.installation()
        engine._options()
        events = profile.observe(
            ResultMessage('success', 0, 0, False, 1, 'session', result='Output')
        )
        receipt = first_of(events, 'installation_receipt')['receipt']
        self.assertEqual(receipt['coverage']['tool_inventory'], 'unknown')
        self.assertEqual(receipt['coverage']['model'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'trial_native_tool_inventory_mismatch'):
            profile.observe(
                SystemMessage('init', {'tools': ['Bash', 'mcp__fixture__fixture_read']})
            )

    def test_prompt_and_folder_must_match_what_was_installed(self):
        profile, engine, _manifest, _workspace = self.installation()
        installed_prompt = profile.system_prompt
        profile.system_prompt = 'Silently reduced owner instructions'
        with self.assertRaisesRegex(ValueError, 'trial_prompt_installation_mismatch'):
            engine._options()
        profile.system_prompt = installed_prompt
        engine.cwd = str(TEST_ROOT)
        with self.assertRaisesRegex(ValueError, 'trial_workspace_installation_mismatch'):
            engine._options()

    def test_a_broker_for_another_grant_cannot_bind(self):
        from improvement_sandbox import FixtureBroker

        profile, _engine, manifest, workspace = self.installation()
        foreign = IC.TrialProfile(self.pin, FixtureBroker([], 'd' * 64), profile.system_prompt)
        with self.assertRaisesRegex(ValueError, 'trial_fixture_installation_mismatch'):
            foreign.bind_installation(manifest, workspace, 'c' * 64)

    # Engine options

    def test_options_drop_every_chat_plugin_setting_and_tool(self):
        engine = self.engine(self.profile())
        refuse_mcp = AssertionError('the production MCP servers were loaded')
        with patch.object(engine, '_mcp_servers', side_effect=refuse_mcp):
            options = engine._options()
        self.assertEqual(options.model, self.pin['model'])
        self.assertEqual(options.effort, 'medium')
        self.assertEqual(options.system_prompt, 'Exact owner instructions\r\n')
        for name in EMPTY_OPTION_LISTS:
            self.assertEqual(getattr(options, name), [], name)
        self.assertEqual(options.agents, {})
        self.assertEqual(options.hooks, {})
        self.assertEqual(set(options.mcp_servers), {'fixture'})
        self.assertEqual(options.allowed_tools, ['mcp__fixture__fixture_read'])
        self.assertTrue(options.strict_mcp_config)
        self.assertEqual(options.permission_mode, 'default')
        self.assertFalse(options.continue_conversation)
        self.assertIsNone(options.resume)
        self.assertIsNone(options.session_id)
        self.assertIsNone(options.fallback_model)
        self.assertIsNone(options.max_budget_usd)
        self.assertIsNone(options.max_turns)
        self.assertEqual(options.max_buffer_size, 8 * 1024 * 1024)
        self.assertIn('no-session-persistence', options.extra_args)
        self.assertTrue(json.loads(options.settings)['disableAllHooks'])
        verdict = asyncio.run(options.can_use_tool('Bash', {'command': 'touch outside'}, None))
        self.assertEqual(verdict.behavior, 'deny')

    def test_an_old_session_id_cannot_be_resumed(self):
        engine = self.engine(self.profile())
        engine.session_id = 'old-arm-session'
        with self.assertRaisesRegex(ValueError, 'trial_resume_forbidden'):
            engine._options()

    def test_only_the_pinned_binary_counts_as_available(self):
        binary = Path(self.pin['cli_path'])
        binary.write_text('Synthetic file only; never execute')
        engine = self.engine(self.profile())
        no_fallback = AssertionError('fell back to the ambient CLI')
        with patch('claude_cli.find_claude_cli', side_effect=no_fallback):
            self.assertTrue(engine.is_available())
            binary.unlink()
            self.assertFalse(engine.is_available())

    # Observations

    def test_final_bytes_are_exact_and_missing_usage_stays_null(self):
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

        profile = self.profile()
        narration = AssistantMessage([TextBlock('Intermediate narration')], model='observed-model')
        self.assertFalse(has_event(profile.observe(narration), 'artifact'))
        final = ResultMessage(
            'success', 10, 5, False, 1, 'session', result='```json\r\n{}\r\n```\r\n'
        )
        events = profile.observe(final)
        self.assertEqual(first_of(events, 'artifact')['content'].encode(), final.result.encode())
        usage = first_of(events, 'usage')
        self.assertIsNone(usage['usage'])
        self.assertIsNone(usage['cost_usd'])
        self.assertEqual(profile.observed_models, {'observed-model'})
        self.assertEqual(profile.actual_reasoning_coverage, 'unknown')

    def test_no_result_differs_from_a_reported_zero_cost(self):
        from claude_agent_sdk import ResultMessage

        zero_usage = {'input_tokens': 0, 'output_tokens': 0}
        message = ResultMessage(
            'success', 0, 0, False, 1, 'session', usage=zero_usage, total_cost_usd=0.0
        )
        events = self.profile().observe(message)
        self.assertFalse(has_event(events, 'artifact'))
        self.assertEqual(first_of(events, 'usage')['cost_usd'], 0.0)
        self.assertEqual(first_of(events, 'terminal')['artifact_status'], 'unknown')

    def test_a_tool_the_trial_lacks_is_logged_as_denied(self):
        from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

        profile = self.profile()
        call = ToolUseBlock('outside', 'Bash', {'command': 'forbidden'})
        profile.observe(AssistantMessage([call], model=self.pin['model']))
        refusal = ToolResultBlock('outside', 'Tool is not available', is_error=True)
        events = profile.observe(UserMessage([refusal]))
        denied_bash = (
            event['type'] == 'tool_denied' and event['name'] == 'Bash' for event in events
        )
        self.assertTrue(any(denied_bash), events)
        self.assertEqual(profile.denials[0]['tool_use_id'], 'outside')

    def test_an_outside_tool_that_succeeds_breaks_isolation(self):
        from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

        profile = self.profile()
        call = ToolUseBlock('outside', 'Read', {'file_path': 'outside'})
        profile.observe(AssistantMessage([call], model=self.pin['model']))
        success = ToolResultBlock('outside', 'Unexpected success', is_error=False)
        with self.assertRaisesRegex(ValueError, 'trial_unknown_tool_execution'):
            profile.observe(UserMessage([success]))

    def test_provider_errors_keep_status_and_leave_usage_unknown(self):
        from claude_agent_sdk import AssistantMessage, ResultMessage

        profile = self.profile()
        first = profile.observe(AssistantMessage([], model=self.pin['model'], error='rate_limit'))
        self.assertEqual(first[0].get('error'), 'rate_limit')
        failed = ResultMessage(
            'error_during_execution',
            0,
            0,
            True,
            1,
            'session',
            errors=['rate_limit'],
            api_error_status=429,
        )
        events = profile.observe(failed)
        terminal = first_of(events, 'terminal')
        self.assertEqual(terminal.get('api_error_status'), 429)
        self.assertEqual(terminal.get('errors'), ['rate_limit'])
        self.assertIsNone(first_of(events, 'usage')['usage'])

    # Full query through the engine

    def test_a_transport_failure_reports_its_type_and_status(self):
        class QuotaFailure(Exception):
            status_code = 429

        client = scripted_client(connect_error=QuotaFailure('Synthetic quota failure'))
        error = first_of(self.collect(self.profile(), client), 'error')
        self.assertEqual(error.get('error_type'), 'QuotaFailure')
        self.assertEqual(error.get('status_code'), 429)

    def test_no_query_is_sent_until_the_host_gives_permission(self):
        from claude_agent_sdk import ResultMessage

        sent = []

        async def refuse_start():
            raise RuntimeError('host_engine_start_not_acknowledged')

        done = ResultMessage('success', 0, 0, False, 1, 'session', result='Done')
        client = scripted_client(messages=(done,), prompts=sent)
        events = self.collect(self.profile(refuse_start), client)
        self.assertFalse(sent)
        self.assertTrue(has_event(events, 'error'))

    def test_query_after_ack_streams_raw_trial_observations(self):
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

        steps = []

        async def acknowledge():
            steps.append('durable_ack')

        replies = (
            AssistantMessage([TextBlock('Interim, not the product')], model=MODEL),
            ResultMessage('success', 0, 0, False, 1, 'session', result='Exact final\r\n'),
        )
        client = scripted_client(messages=replies, log=steps)
        no_generic_mapper = patch(
            'claude_sdk_engine.map_message',
            side_effect=AssertionError('the generic mapper would lose unknown usage'),
        )
        events = self.collect(self.profile(acknowledge), client, no_generic_mapper)
        self.assertEqual(steps, ['connected', 'durable_ack', 'query', 'disconnected'])
        artifacts = [event['content'] for event in events if event['type'] == 'artifact']
        self.assertEqual(artifacts, ['Exact final\r\n'])
        self.assertIsNone(first_of(events, 'usage')['usage'])


class AdapterVerificationTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            IC is not None and hasattr(IC, 'ClaudeTrialAdapter'),
            'improvement_claude has no ClaudeTrialAdapter',
        )
        self.pin = {
            'version': 1,
            'provider': 'anthropic-cli',
            'engine_id': 'claude-sdk',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': str(TEST_ROOT / 'claude.exe'),
            'cli_hash': 'a' * 64,
            'cli_version': '2.1.304',
            'sdk_version': '0.2.116',
            'profile_version': IC.PROFILE_VERSION,
            'profile_hash': 'b' * 64,
        }
        signed_in = {
            'logged_in': True,
            'method': 'claude.ai',
            'provider': 'firstParty',
            'plan': 'max',
        }
        self.observation = {
            'platform': 'win32',
            'cli_hash': 'a' * 64,
            'cli_version': '2.1.304',
            'sdk_version': '0.2.116',
            'profile_hash': 'b' * 64,
            'managed_policy': 'absent',
            'auth': signed_in,
        }

    def verify(self):
        verified_runtimes = {('win32', '2.1.304', 'a' * 64, '0.2.116')}
        with (
            patch.object(IC, '_runtime_observation', return_value=self.observation),
            patch.object(IC, 'VERIFIED_NATIVE_RUNTIMES', verified_runtimes),
            patch.object(IC, '_profile_qualification', return_value='c' * 64),
        ):
            return IC.ClaudeTrialAdapter(self.pin).verify()

    def test_a_fresh_profile_is_not_qualified_by_an_older_runtime(self):
        pin = {**self.pin, 'profile_hash': IC.profile_hash()}
        no_probe = AssertionError('an unqualified profile probed the native auth or version')
        with patch.object(IC, '_runtime_observation', side_effect=no_probe):
            result = IC.ClaudeTrialAdapter(pin).verify()
        self.assertFalse(result['supported'])
        self.assertEqual(result['reason'], 'native_profile_unqualified')

    def test_a_supported_runtime_gets_a_capability_hash_and_no_account_data(self):
        result = self.verify()
        self.assertTrue(result['supported'], result)
        self.assertEqual(result['requested']['model'], 'claude-opus-5-5')
        self.assertEqual(result['requested']['reasoning'], 'medium')
        self.assertEqual(len(result['capability_hash']), 64)
        self.assertNotIn('email', json.dumps(result))
        self.assertNotIn('token', json.dumps(result))

    def test_a_managed_policy_that_is_present_or_unknown_is_unsupported(self):
        for state in ('unknown', 'present'):
            self.observation['managed_policy'] = state
            self.assertFalse(self.verify()['supported'])

    def test_any_runtime_or_plan_drift_is_unsupported(self):
        for field, drifted in RUNTIME_DRIFTS:
            expected = self.observation[field]
            self.observation[field] = drifted
            with self.subTest(field=field):
                self.assertFalse(self.verify()['supported'])
            self.observation[field] = expected
        self.observation['auth']['plan'] = 'enterprise'
        self.assertFalse(self.verify()['supported'])

    def test_a_missing_runtime_gives_a_reason_and_builds_no_engine(self):
        no_engine = AssertionError('an engine was built before verification')
        with (
            patch.object(IC, '_runtime_observation', side_effect=OSError('native unavailable')),
            patch.object(IC, '_profile_qualification', return_value='c' * 64),
            patch('claude_cli.claude_engine', side_effect=no_engine),
        ):
            result = IC.ClaudeTrialAdapter(self.pin).verify()
        self.assertFalse(result['supported'])
        self.assertEqual(result['reason'], 'runtime_unavailable')

    def test_an_unknown_binary_is_never_run_even_to_ask_its_version(self):
        stranger = TEST_ROOT / 'unverified-binary'
        stranger.write_text('Never execute this file')
        pin = {**self.pin, 'cli_path': str(stranger)}
        no_exec = AssertionError('the unverified binary was executed')
        with (
            patch.object(IC, 'profile_hash', return_value='b' * 64),
            patch.object(IC, '_managed_policy', return_value='absent'),
            patch.object(IC.subprocess, 'run', side_effect=no_exec),
        ):
            observed = IC._runtime_observation(pin)
        self.assertEqual(observed['auth'], {})

    def test_qualification_needs_every_runtime_field_to_match(self):
        import improvement_native_qualifications as registry

        pin = self.pin
        entry = (
            'win32',
            pin['cli_version'],
            pin['cli_hash'],
            pin['sdk_version'],
            pin['profile_version'],
            pin['profile_hash'],
        )
        with patch.object(registry, 'QUALIFIED_PROFILES', {entry: 'd' * 64}):
            self.assertEqual(registry.profile_qualification(pin, 'win32'), 'd' * 64)
            self.assertIsNone(registry.profile_qualification(pin, 'linux'))
            for field in QUALIFICATION_FIELDS:
                with self.subTest(field=field):
                    changed = {**pin, field: 'changed'}
                    self.assertIsNone(registry.profile_qualification(changed, 'win32'))
        # Only a real evidence hash counts; a flag or a placeholder does not.
        for forged in (True, 'caller-ready', None):
            with patch.object(registry, 'QUALIFIED_PROFILES', {entry: forged}):
                self.assertIsNone(registry.profile_qualification(pin, 'win32'))


if __name__ == '__main__':
    unittest.main()
