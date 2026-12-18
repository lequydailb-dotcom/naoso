"""Native skill-tool installation per manifest version: genuine SDK handlers fed with made-up messages."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from improvement_claude import TrialProfile
from improvement_sandbox import (
    FixtureBroker,
    TrialWorkspace,
    _effective_hash,
    _manifest,
    trial_system_prompt,
)
from improvement_skill_asset_broker import SkillAssetBroker
from improvement_store import _hash, _json
from test_improvement_skill_asset_broker import manifest as make_manifest, request as asset_request

SAMPLE = 'mcp__fixture__fixture_read'
ABILITY = 'mcp__skill__skill_asset_read'


class VersionedAbilityInputTests(unittest.TestCase):
    def test_nested_native_qualification_injections_keep_contiguous_sse_indexes(self):
        import test_improvement_runtime_qualification as qualification

        append = getattr(qualification, 'append_tool_calls', None)
        self.assertIsNotNone(
            append, 'Nested qualification replies need one composable SSE index allocator'
        )
        body_bytes = b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n'
        body_bytes = append(body_bytes, [('asset-read', ABILITY, {'asset_id': 'asset-a'})])
        body_bytes = append(body_bytes, [('outside-a', 'Bash', {}), ('outside-b', 'Read', {})])
        vals = [
            json.loads(text_line[6:])
            for text_line in body_bytes.decode().splitlines()
            if text_line.startswith('data: ')
        ]
        for variant in ('content_block_start', 'content_block_delta', 'content_block_stop'):
            self.assertEqual(
                [item_value['index'] for item_value in vals if item_value['type'] == variant],
                [0, 1, 2],
            )
        self.assertEqual(
            [
                item_value['content_block']['id']
                for item_value in vals
                if item_value['type'] == 'content_block_start'
            ],
            ['asset-read', 'outside-a', 'outside-b'],
        )

    def test_new_input_pins_view_and_asset_but_prompt_contains_only_read_descriptor(self):
        spec = make_manifest() | {'version': 3}
        self.assertEqual(_manifest(spec), spec)
        instruction = trial_system_prompt(spec)
        self.assertIn(spec['baseline_context']['content'], instruction)
        self.assertIn(_json(spec['public_contract']['content']), instruction)
        self.assertIn(ABILITY, instruction)
        self.assertIn(_json(asset_request(spec)), instruction)
        self.assertNotIn(spec['assets'][0]['content'], instruction)
        self.assertEqual(_effective_hash(spec), _effective_hash(spec | {'version': 2}))
        altered = copy.deepcopy(spec)
        altered['effective_view']['view_hash'] = 'e' * 64
        self.assertNotEqual(_effective_hash(spec), _effective_hash(altered))

    def test_old_prompts_and_input_hashes_remain_byte_exact(self):
        present = make_manifest()
        previous = {
            lookup_key: item_value
            for lookup_key, item_value in present.items()
            if lookup_key != 'effective_view'
        } | {'version': 1}
        wanted = (
            previous['baseline_context']['content']
            + '\n\n<effective_assets>\n'
            + _json(previous['assets'])
            + '\n</effective_assets>\n\n<public_acceptance>\n'
            + _json(previous['public_contract']['content'])
            + '\n</public_acceptance>'
        )
        for entry in (previous, present):
            self.assertEqual(_manifest(entry), entry)
            self.assertEqual(trial_system_prompt(entry).encode(), wanted.encode())
        self.assertNotEqual(_hash(present), _hash(present | {'version': 3}))

    def test_v3_broker_returns_only_pinned_bytes_and_strict_single_ability_schema(self):
        spec = make_manifest() | {'version': 3}
        mediator = SkillAssetBroker(spec, trial_id='trial-v3', attempt=1, input_hash=_hash(spec))
        outcome = mediator.read(asset_request(spec))
        self.assertEqual(outcome['content'], spec['assets'][0]['content'])
        self.assertEqual(outcome['input_hash'], _hash(spec))
        for assets in (
            [],
            [spec['assets'][0]] * 2,
            [spec['assets'][0] | {'path': 'agents/foreign.md'}],
        ):
            with self.subTest(assets=assets), self.assertRaises(ValueError):
                _manifest(spec | {'assets': assets})


class NativeSkillProfileTests(unittest.TestCase):
    def installation(self, version=3):
        scratch = tempfile.TemporaryDirectory(prefix='native-skill-profile-')
        self.addCleanup(scratch.cleanup)
        base_dir = Path(scratch.name)
        spec = make_manifest() | {'version': version}
        if version == 1:
            spec.pop('effective_view')
        anchor = {
            'provider': 'anthropic-cli',
            'model': 'claude-opus-5-5',
            'reasoning': 'medium',
            'cli_path': str(base_dir / 'never-executed.exe'),
            'sdk_version': '0.2.116',
        }
        spec['engine_config_hash'] = _hash(anchor)
        sandbox = TrialWorkspace(base_dir / 'workspaces').prepare('trial-v3', 1, spec)
        self.addCleanup(TrialWorkspace(base_dir / 'workspaces').cleanup, 'trial-v3', 1)
        settings = TrialProfile(
            anchor,
            FixtureBroker(spec['case']['fixtures'], spec['grant_hash']),
            trial_system_prompt(spec),
        )
        settings.bind_installation(spec, sandbox, 'c' * 64)
        driver = SimpleNamespace(session_id=None, cwd=sandbox['path'], _on_stderr=lambda _: None)
        return settings, driver, spec, sandbox

    def handlers(self, profile, engine):
        # Grab the raw SDK @tool handler before create_sdk_mcp_server wraps it.
        from unittest.mock import patch
        import claude_agent_sdk

        observed_value = claude_agent_sdk.create_sdk_mcp_server
        handlers = {}

        def capture(name, *, tools):
            handlers.update({instrument.name: instrument.handler for instrument in tools})
            return observed_value(name, tools=tools)

        with patch.object(claude_agent_sdk, 'create_sdk_mcp_server', side_effect=capture):
            opts = profile.options(engine)
        return opts, handlers

    def test_only_bound_v3_has_two_closed_tools_and_legacy_holds_sample_inventory(self):
        for revision in (1, 2, 3):
            settings, driver, spec, _ = self.installation(revision)
            opts, handlers = self.handlers(settings, driver)
            wanted = [SAMPLE, ABILITY] if revision == 3 else [SAMPLE]
            self.assertEqual(opts.allowed_tools, wanted)
            self.assertEqual(
                set(opts.mcp_servers), {'fixture', 'skill'} if revision == 3 else {'fixture'}
            )
            self.assertEqual(
                set(handlers),
                {'fixture_read', 'skill_asset_read'} if revision == 3 else {'fixture_read'},
            )
            self.assertEqual(opts.tools, [])
            self.assertEqual(opts.setting_sources, [])
            self.assertTrue(opts.strict_mcp_config)
            if revision == 3:
                outcome = asyncio.run(handlers['skill_asset_read'](asset_request(spec)))
                self.assertIs(outcome['is_error'], False)
                self.assertEqual(
                    json.loads(outcome['content'][0]['text'])['content'],
                    spec['assets'][0]['content'],
                )
                denied = asyncio.run(
                    handlers['skill_asset_read'](asset_request(spec) | {'asset_id': 'foreign'})
                )
                self.assertIs(denied['is_error'], True)
                self.assertNotIn(spec['assets'][0]['content'], str(denied))

    def completed(self, *, native_error=False, alter=None):
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        settings, driver, spec, sandbox = self.installation()
        _, handlers = self.handlers(settings, driver)
        occurrences = settings.observe(
            SystemMessage('init', {'tools': [SAMPLE, ABILITY], 'session_id': 'session-a'})
        )
        arguments = asset_request(spec)
        occurrences += settings.observe(
            AssistantMessage(
                [ToolUseBlock('read-a', ABILITY, arguments)],
                model=settings.pin['model'],
                session_id='session-a',
            )
        )
        reply = asyncio.run(handlers['skill_asset_read'](arguments))
        contents = copy.deepcopy(reply['content'])
        if alter:
            alter(contents)
        occurrences += settings.observe(
            UserMessage([ToolResultBlock('read-a', contents, native_error)])
        )
        occurrences += settings.observe(
            ResultMessage('success', 0, 0, False, 1, 'session-a', result='synthetic output')
        )
        ticket = next(
            occurrence['receipt']
            for occurrence in occurrences
            if occurrence['type'] == 'installation_receipt'
        )
        return settings, spec, sandbox, occurrences, ticket

    def test_actual_handler_and_typed_native_messages_yield_independent_read_summary(self):
        from improvement_skill_asset_proof import correlate_asset_reads

        _, spec, sandbox, occurrences, ticket = self.completed()
        self.assertEqual(ticket['version'], 3)
        self.assertEqual(ticket['effective_view'], spec['effective_view'])
        self.assertEqual(ticket['asset_revisions'][0]['observed_use'], 'observed')
        evidence_blob = correlate_asset_reads(spec, sandbox, occurrences)
        self.assertEqual(evidence_blob['verdict'], 'pass')
        self.assertEqual(ticket['asset_read_proofs'], evidence_blob['proofs'])
        self.assertEqual(ticket['coverage']['reasoning'], 'unknown')
        self.assertIsNone(ticket['actual_reasoning'])
        native = next(
            occurrence for occurrence in occurrences if occurrence['type'] == 'tool_result'
        )
        self.assertIs(native['native_is_error'], False)

    def test_absent_read_error_or_changed_native_response_may_not_claim_observed_use(self):
        from claude_agent_sdk import ResultMessage, SystemMessage

        settings, driver, _, _ = self.installation()
        settings.options(driver)
        settings.observe(
            SystemMessage('init', {'tools': [SAMPLE, ABILITY], 'session_id': 'session-a'})
        )
        occurrences = settings.observe(
            ResultMessage('success', 0, 0, False, 1, 'session-a', result='I used the skill')
        )
        ticket = next(
            occurrence['receipt']
            for occurrence in occurrences
            if occurrence['type'] == 'installation_receipt'
        )
        self.assertEqual(ticket['asset_read_proofs'], [])
        self.assertEqual(ticket['asset_revisions'][0]['observed_use'], 'unknown')
        for kwargs in (
            {'native_error': True},
            {'native_error': None},
            {'alter': lambda content: content[0].update(text='forged response')},
        ):
            with self.subTest(kwargs=kwargs):
                *_, ticket = self.completed(**kwargs)
                self.assertEqual(ticket['asset_read_proofs'], [])
                self.assertEqual(ticket['asset_revisions'][0]['observed_use'], 'unknown')


class NativeAbilityCheckerTests(unittest.TestCase):
    def records(self):
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )
        from test_improvement_trial_checks import TrialChecksTests

        log_entry = TrialChecksTests()
        log_entry.setUp()
        view = {'view_id': 'view-a', 'view_hash': 'a' * 64, 'binding_hash': 'b' * 64}
        log_entry.manifest.update(version=3, effective_view=view)
        log_entry.request.update(
            version=4,
            view=view,
            lineage={
                'version': 1,
                'context_id': 'context-a',
                'definition_hash': 'd' * 64,
                'comparison_id': 'comparison-a',
                'comparison_hash': 'e' * 64,
                'matrix_hash': 'f' * 64,
                'arm_ordinal': 1,
                'arm_hash': log_entry.request['pins']['candidate_bundle_hash'],
                'candidate_id': 'candidate-a',
                'pair_id': '1' * 64,
                'cell_position': 0,
            },
        )
        scratch = tempfile.TemporaryDirectory(prefix='native-skill-checker-')
        self.addCleanup(scratch.cleanup)
        workspaces = TrialWorkspace(Path(scratch.name) / 'workspaces')
        log_entry.workspace = workspaces.prepare('trial-1', 1, log_entry.manifest)
        self.addCleanup(workspaces.cleanup, 'trial-1', 1)
        anchor = {
            lookup_key: log_entry.request['engine_config'][lookup_key]
            for lookup_key in ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
        }
        mediator = FixtureBroker(
            log_entry.manifest['case']['fixtures'], log_entry.manifest['grant_hash']
        )
        settings = TrialProfile(anchor, mediator, trial_system_prompt(log_entry.manifest))
        settings.bind_installation(log_entry.manifest, log_entry.workspace, log_entry.capability)
        _, handlers = NativeSkillProfileTests.handlers(
            self,
            settings,
            SimpleNamespace(
                session_id=None, cwd=log_entry.workspace['path'], _on_stderr=lambda _: None
            ),
        )
        arguments = asset_request(log_entry.manifest)
        occurrences = settings.observe(
            SystemMessage('init', {'tools': [SAMPLE, ABILITY], 'session_id': 'session-1'})
        )
        occurrences += settings.observe(
            AssistantMessage(
                [ToolUseBlock('asset-a', ABILITY, arguments)],
                model=anchor['model'],
                session_id='session-1',
            )
        )
        reply = asyncio.run(handlers['skill_asset_read'](arguments))
        occurrences += settings.observe(
            UserMessage([ToolResultBlock('asset-a', reply['content'], False)])
        )
        mediator.read(
            'fixture.read', {'snapshot_id': 'snapshot-1'}, 'v1', log_entry.manifest['grant_hash']
        )
        occurrences += settings.observe(
            ResultMessage('success', 0, 0, False, 1, 'session-1', result='{"value":42}\r\n')
        )
        log_entry.events = occurrences
        log_entry.receipt = next(
            occurrence['receipt']
            for occurrence in occurrences
            if occurrence['type'] == 'installation_receipt'
        )
        log_entry.rebuild_packets(fixture=mediator.events)
        return log_entry

    def test_full_checker_recomputes_read_and_retains_all18_and_reasoning_unrecognized(self):
        log_entry = self.records()
        db_rows = log_entry.check()
        self.assertEqual(len(db_rows), 18)
        self.assertEqual(db_rows['asset_observed_use']['verdict'], 'pass', db_rows)
        for lookup_key in (
            'installation',
            'tool_inventory',
            'side_effects',
            'event_coverage',
            'asset_installation',
        ):
            self.assertEqual(db_rows[lookup_key]['verdict'], 'pass', db_rows[lookup_key])
        self.assertEqual(db_rows['actual_reasoning']['verdict'], 'unknown')
        self.assertTrue(
            all(db_row['evidence']['business_proof'] is False for db_row in db_rows.values())
        )

    def test_forged_or_changed_summary_may_not_replace_raw_native_read(self):
        log_entry = self.records()
        log_entry.events = [
            occurrence
            for occurrence in log_entry.events
            if occurrence['type'] != 'skill_asset_broker_observation'
        ]
        log_entry.rebuild_packets()
        self.assertNotEqual(log_entry.check()['asset_observed_use']['verdict'], 'pass')
        log_entry = self.records()
        log_entry.receipt['asset_read_proofs'][0]['tool_use_id'] = 'fabricated-call'
        log_entry.rebuild_packets()
        self.assertEqual(log_entry.check()['asset_observed_use']['verdict'], 'fail')

    def test_claimed_observed_use_without_proof_and_additional_receipt_fields_fail_closed(self):
        log_entry = self.records()
        log_entry.receipt['asset_read_proofs'] = []
        log_entry.rebuild_packets()
        self.assertEqual(log_entry.check()['asset_observed_use']['verdict'], 'fail')
        log_entry = self.records()
        log_entry.receipt['understood'] = True
        log_entry.rebuild_packets()
        self.assertEqual(log_entry.check()['installation']['verdict'], 'fail')

    def test_absent_native_optional_error_stays_unrecognized_without_global_default(self):
        log_entry = self.records()
        for occurrence in log_entry.events:
            if occurrence['type'] == 'tool_result':
                occurrence['is_error'] = occurrence['native_is_error'] = None
        log_entry.receipt['asset_read_proofs'] = []
        log_entry.receipt['asset_revisions'][0]['observed_use'] = 'unknown'
        log_entry.rebuild_packets()
        db_rows = log_entry.check()
        self.assertEqual(db_rows['asset_observed_use']['verdict'], 'unknown')
        self.assertEqual(db_rows['side_effects']['verdict'], 'unknown')


if __name__ == '__main__':
    unittest.main()
