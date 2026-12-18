"""Pure vectors for the inventory policy; no SDK, client, file or native process."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import json
import subprocess
import unittest

from improvement_query_dispatch import validate_query_dispatch


CLI = r'C:\Trusted Tools\claude.exe'
CWD = r'D:\Trial Workspace\owned'
PROMPT = 'Owner rule\nCafé "quoted" \\tail'
SAMPLE = 'mcp__fixture__fixture_read'
ABILITY = 'mcp__skill__skill_asset_read'


def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def normal(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False
    )


def vector(policy='fixture_only', version=2):
    tools = [SAMPLE] if policy == 'fixture_only' else [SAMPLE, ABILITY]
    servers = {'fixture': {'type': 'sdk', 'name': 'fixture'}}
    if len(tools) == 2:
        servers['skill'] = {'type': 'sdk', 'name': 'skill'}
    anchor = {
        'version': version,
        'cli_path': CLI,
        'model': 'selected-model',
        'reasoning': 'medium',
        'prompt_hash': sha(PROMPT),
        'cwd': CWD,
        'tools': tools,
    }
    if version == 2:
        anchor['tool_policy'] = policy
    arguments = [
        CLI,
        '--output-format',
        'stream-json',
        '--verbose',
        '--system-prompt',
        PROMPT,
        '--tools',
        '',
        '--allowedTools',
        ','.join(tools),
        '--model',
        'selected-model',
        '--permission-prompt-tool',
        'stdio',
        '--permission-mode',
        'default',
        '--settings',
        '{"fastMode":false,"disableAllHooks":true}',
        '--mcp-config',
        normal({'mcpServers': servers}),
        '--strict-mcp-config',
        '--setting-sources=',
        '--no-session-persistence',
        '--disable-slash-commands',
        '--no-chrome',
        '--restricted',
        '--safe-mode',
        '--effort',
        'medium',
        '--input-format',
        'stream-json',
    ]
    return anchor, arguments


def validate(pin, args):
    return validate_query_dispatch(
        args,
        command_line=subprocess.list2cmdline(args),
        executable=None,
        cwd=CWD,
        creationflags=0x08000006,
        expected=pin,
    )


class QueryDispatchPolicyTests(unittest.TestCase):
    def test_sample_only_policy_accepts_exact_single_server_without_granting_ability(self):
        anchor, arguments = vector()
        outcome = validate(anchor, arguments)
        self.assertEqual(
            (outcome['version'], outcome['tool_policy'], outcome['tools']),
            (2, 'fixture_only', [SAMPLE]),
        )
        self.assertEqual(outcome['expected_hash'], sha(normal(anchor)))
        self.assertEqual(
            outcome['mcp_config_hash'],
            sha(normal({'mcpServers': {'fixture': {'type': 'sdk', 'name': 'fixture'}}})),
        )
        self.assertTrue(all(item_value == 'unknown' for item_value in outcome['coverage'].values()))

    def test_pinned_ability_policy_accepts_only_exact_two_read_tools(self):
        anchor, arguments = vector('pinned_skill')
        outcome = validate(anchor, arguments)
        self.assertEqual(
            (outcome['version'], outcome['tool_policy'], outcome['tools']),
            (2, 'pinned_skill', [SAMPLE, ABILITY]),
        )
        self.assertEqual(outcome['expected_hash'], sha(normal(anchor)))

    def test_legacy_version_one_result_bytes_and_two_tool_policy_are_unchanged(self):
        anchor, arguments = vector('pinned_skill', 1)
        outcome = validate(anchor, arguments)
        wanted = {
            'version': 1,
            'verdict': 'pass',
            'basis': 'query_argument_consistency',
            'model': 'selected-model',
            'reasoning': 'medium',
            'prompt_hash': sha(PROMPT),
            'tools': [SAMPLE, ABILITY],
            'argv_hash': sha(normal(arguments)),
            'command_line_hash': sha(subprocess.list2cmdline(arguments)),
            'cli_path_hash': sha(CLI),
            'cwd_hash': sha(CWD),
            'settings_hash': sha(normal({'fastMode': False, 'disableAllHooks': True})),
            'mcp_config_hash': sha(arguments[arguments.index('--mcp-config') + 1]),
            'expected_hash': sha(normal(anchor)),
            'creationflags': 0x08000006,
            'coverage': {
                'os_boundary': 'unknown',
                'image': 'unknown',
                'provider_acceptance': 'unknown',
                'internal_reasoning': 'unknown',
            },
        }
        self.assertEqual(normal(outcome).encode(), normal(wanted).encode())
        fixture_pin, fixture_args = vector('fixture_only', 1)
        with self.assertRaisesRegex(ValueError, '^invalid_query_dispatch$'):
            validate(fixture_pin, fixture_args)
        anchor['tool_policy'] = 'pinned_skill'
        with self.assertRaises(ValueError):
            validate(anchor, arguments)

    def test_policy_and_inventory_may_not_be_swapped_or_extended(self):
        for rule_set in ('fixture_only', 'pinned_skill'):
            anchor, arguments = vector(rule_set)
            for altered in (
                [ABILITY],
                [],
                [SAMPLE, 'Bash'],
                list(reversed([SAMPLE, ABILITY])),
                [SAMPLE, SAMPLE],
            ):
                bad = copy.deepcopy(anchor)
                bad['tools'] = altered
                with self.subTest(policy=rule_set, tools=altered), self.assertRaises(ValueError):
                    validate(bad, arguments)
            counterpart = copy.deepcopy(anchor)
            counterpart['tool_policy'] = (
                'pinned_skill' if rule_set == 'fixture_only' else 'fixture_only'
            )
            with self.assertRaises(ValueError):
                validate(counterpart, arguments)

    def test_unrecognized_policy_version_and_schema_confusion_decline_generically(self):
        anchor, arguments = vector()
        edits = [
            {'tool_policy': item_value}
            for item_value in ('', 'all', 'improver', True, None, [], {})
        ]
        edits += [{'version': item_value} for item_value in (True, False, 0, 3, '2', 2.0)]
        edits += [{'role': 'improver'}, {'purpose': 'query'}]
        for delta in edits:
            with (
                self.subTest(change=delta),
                self.assertRaisesRegex(ValueError, '^invalid_query_dispatch$'),
            ):
                validate(anchor | delta, arguments)
        del anchor['tool_policy']
        with self.assertRaises(ValueError):
            validate(anchor, arguments)

    def test_sample_only_mcp_turns_down_added_ability_external_or_twin_descriptor(self):
        anchor, arguments = vector()
        invalid = [
            normal(
                {
                    'mcpServers': {
                        'fixture': {'type': 'sdk', 'name': 'fixture'},
                        'skill': {'type': 'sdk', 'name': 'skill'},
                    }
                }
            ),
            normal({'mcpServers': {'fixture': {'type': 'stdio', 'command': 'foreign'}}}),
            '{"mcpServers":{"fixture":{"type":"sdk","name":"fixture"},"fixture":{"type":"sdk","name":"fixture"}}}',
            normal({'mcpServers': {}}),
        ]
        for conf in invalid:
            altered = list(arguments)
            altered[altered.index('--mcp-config') + 1] = conf
            with (
                self.subTest(config=conf),
                self.assertRaisesRegex(ValueError, '^invalid_query_dispatch$'),
            ):
                validate(anchor, altered)

    def test_new_policy_holds_model_prompt_settings_and_flag_grammar_closed(self):
        anchor, arguments = vector()
        for toggle, item_value in (
            ('--model', 'foreign'),
            ('--effort', 'low'),
            ('--system-prompt', 'changed'),
            ('--allowedTools', SAMPLE + ',' + ABILITY),
            ('--settings', '{"fastMode":0,"disableAllHooks":true}'),
        ):
            altered = list(arguments)
            altered[altered.index(toggle) + 1] = item_value
            with self.subTest(flag=toggle), self.assertRaises(ValueError):
                validate(anchor, altered)
        for toggle in ('--resume', '--thinking', '--plugin-dir'):
            with self.subTest(flag=toggle), self.assertRaises(ValueError):
                validate(anchor, arguments + [toggle, 'foreign'])

    def test_results_are_defensive_and_contain_no_prompt_paths_or_raw_config(self):
        anchor, arguments = vector()
        earlier = normal(anchor), normal(arguments)
        outcome = validate(anchor, arguments)
        outcome['tools'].append(ABILITY)
        outcome['coverage']['os_boundary'] = 'pass'
        again = validate(anchor, arguments)
        self.assertEqual(again['tools'], [SAMPLE])
        self.assertEqual(again['coverage']['os_boundary'], 'unknown')
        self.assertEqual(earlier, (normal(anchor), normal(arguments)))
        for forbidden in (PROMPT, CLI, CWD, '--settings', 'mcpServers'):
            self.assertNotIn(forbidden, normal(again))


if __name__ == '__main__':
    unittest.main()
