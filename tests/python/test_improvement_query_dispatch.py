"""Checks for the closed SDK116 query argv grammar on Windows.

Everything here is pure: the validator only reads the argv, the raw command line and
the pin it is handed. No CLI is started and no transport ever connects.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from improvement_claude import TrialProfile
from improvement_sandbox import FixtureBroker, TrialWorkspace, trial_system_prompt
from improvement_store import _hash
from test_improvement_skill_asset_broker import manifest as make_manifest

# The validator may be missing on an older tree; setUp turns that into a clear failure.
if importlib.util.find_spec('improvement_query_dispatch'):
    from improvement_query_dispatch import validate_query_dispatch
else:
    validate_query_dispatch = None


CLI = r'C:\Trusted Tools\Claude\claude.exe'
CWD = r'D:\Trial Workspace\trial-a\attempt-2'
FLAGS = 0x08000006
MODEL = 'claude-opus-5-5'
TOOLS = ['mcp__fixture__fixture_read', 'mcp__skill__skill_asset_read']
# Quotes, a backslash, CRLF, accents, CJK and an astral emoji in one prompt.
PROMPT = 'Exact owner "quoted" rule\\tail\r\nCafé 日本語 😀\n'
SETTINGS = '{"fastMode":false,"disableAllHooks":true}'
MCP = {
    'mcpServers': {
        'fixture': {'type': 'sdk', 'name': 'fixture'},
        'skill': {'type': 'sdk', 'name': 'skill'},
    }
}
EFFORTS = ('medium', 'high')

# Flags the SDK116 grammar reads as a flag token followed by a separate value token.
SDK116_VALUE_FLAGS = (
    '--system-prompt',
    '--tools',
    '--allowedTools',
    '--model',
    '--permission-prompt-tool',
    '--permission-mode',
    '--settings',
    '--mcp-config',
    '--effort',
)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )


def command(prompt=PROMPT, effort='medium'):
    """The one argv layout the validator accepts for ``prompt`` at ``effort``."""
    argv = [CLI, '--output-format', 'stream-json', '--verbose']
    for flag, value in (
        ('--system-prompt', prompt),
        ('--tools', ''),
        ('--allowedTools', ','.join(TOOLS)),
        ('--model', MODEL),
        ('--permission-prompt-tool', 'stdio'),
        ('--permission-mode', 'default'),
        ('--settings', SETTINGS),
        ('--mcp-config', canonical(MCP)),
    ):
        argv += [flag, value]
    argv += [
        '--strict-mcp-config',
        '--setting-sources=',
        '--no-session-persistence',
        '--disable-slash-commands',
        '--no-chrome',
        '--restricted',
        '--safe-mode',
    ]
    argv += ['--effort', effort, '--input-format', 'stream-json']
    return argv


def pinned(prompt=PROMPT, effort='medium'):
    """Version 1 pin that matches ``command(prompt, effort)``."""
    return {
        'version': 1,
        'cli_path': CLI,
        'model': MODEL,
        'reasoning': effort,
        'prompt_hash': digest(prompt),
        'cwd': CWD,
        'tools': list(TOOLS),
    }


def as_sdk116(argv):
    """Rewrite an SDK argv into the SDK116 layout the validator reads.

    The native path runs only on SDK 0.2.116 and refuses every other version
    (native_sdk_version_drift), yet the installed SDK floats on 0.2.x. Starting at
    0.2.190 a flag and its value travel as a single ``--flag=value`` argument. Splitting
    them again changes nothing on SDK116's own argv, so the tests below still prove that
    the profile's options carry the right prompt, tools, model, effort, settings and MCP
    config whichever SDK is installed. ``--setting-sources=`` is left alone because it
    is one argument on SDK116 as well.
    """
    tokens = iter(argv)
    shaped = []
    for token in tokens:
        if token in SDK116_VALUE_FLAGS:
            shaped.append(token)
            shaped.append(next(tokens))
            continue
        flag, joined, value = token.partition('=')
        if joined and flag in SDK116_VALUE_FLAGS:
            shaped.extend((flag, value))
        else:
            shaped.append(token)
    return shaped


def with_flag_value(argv, flag, value):
    """Copy of ``argv`` where the token after ``flag`` is ``value``."""
    edited = list(argv)
    edited[edited.index(flag) + 1] = value
    return edited


def without_key(pin, key):
    return {name: value for name, value in pin.items() if name != key}


def _engine_pin(effort, cli_path):
    return {
        'provider': 'anthropic-cli',
        'model': MODEL,
        'reasoning': effort,
        'cli_path': cli_path,
        'sdk_version': '0.2.116',
    }


def _unbound_engine(cwd):
    return SimpleNamespace(session_id=None, cwd=cwd, _on_stderr=lambda _: None)


def _forbidden_sdk_calls():
    """Patches that fail loudly if the transport tries to find, start or connect a CLI."""
    return (
        patch.object(
            SubprocessCLITransport, '_find_cli', side_effect=AssertionError('CLI lookup forbidden')
        ),
        patch.object(
            SubprocessCLITransport, 'connect', side_effect=AssertionError('Connect forbidden')
        ),
        patch('anyio.open_process', side_effect=AssertionError('Process forbidden')),
    )


class QueryDispatchTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            validate_query_dispatch, 'The closed query dispatch validator is not implemented'
        )

    def check(self, argv=None, **overrides):
        """Run the validator with a matching boundary, then apply ``overrides``."""
        if argv is None:
            argv = command()
        boundary = {
            'command_line': subprocess.list2cmdline(argv),
            'executable': None,
            'cwd': CWD,
            'creationflags': FLAGS,
            'expected': pinned(),
        }
        boundary.update(overrides)
        return validate_query_dispatch(argv, **boundary)

    def assertRefused(self, argv=None, **overrides):
        with self.assertRaises(ValueError):
            self.check(argv, **overrides)

    # -- argv produced by the real SDK ---------------------------------------------

    def test_shared_operation_options_meet_fixture_only_version_two_pin(self):
        # OperationProfile hands its work to an unbound TrialProfile with an empty
        # FixtureBroker. Only the shared options and the SDK serialization are
        # checked; no operation workspace, native dispatch or role grant is implied.
        broker = FixtureBroker([], 'a' * 64)
        for effort in EFFORTS:
            profile = TrialProfile(_engine_pin(effort, CLI), broker, PROMPT)
            options = replace(
                profile.options(_unbound_engine(CWD)), permission_prompt_tool_name='stdio'
            )
            argv = as_sdk116(SubprocessCLITransport(prompt='', options=options)._build_command())
            pin = {
                **pinned(effort=effort),
                'version': 2,
                'tool_policy': 'fixture_only',
                'tools': TOOLS[:1],
            }
            with self.subTest(effort=effort):
                verdict = self.check(argv, expected=pin)
                self.assertEqual(verdict['tools'], TOOLS[:1])
                self.assertEqual(verdict['tool_policy'], 'fixture_only')
                self.assertEqual(verdict['reasoning'], effort)

    def test_bound_v3_profile_through_sdk116_builder_fits_the_grammar(self):
        # The workspace, the binding and the options are all real and built on the
        # current OS. Only afterwards are cli_path and cwd swapped for the fixed
        # Windows values; 'stdio' mirrors what SDKClient substitutes on its own.
        for effort in EFFORTS:
            with (
                self.subTest(effort=effort),
                tempfile.TemporaryDirectory(prefix='query-dispatch-') as scratch,
            ):
                root = Path(scratch)
                engine_pin = _engine_pin(effort, str(root / 'never-executed.exe'))
                trial = {**make_manifest(), 'version': 3}
                trial['baseline_context'] = {
                    'content': PROMPT,
                    'hash': digest(PROMPT),
                    'coverage': 'complete',
                }
                trial['engine_config_hash'] = _hash(engine_pin)
                workspaces = TrialWorkspace(root / 'workspaces')
                receipt = workspaces.prepare('query-fixture', 1, trial)
                try:
                    broker = FixtureBroker(trial['case']['fixtures'], trial['grant_hash'])
                    profile = TrialProfile(engine_pin, broker, trial_system_prompt(trial))
                    profile.bind_installation(trial, receipt, 'c' * 64)
                    options = profile.options(_unbound_engine(receipt['path']))
                    self.assertIsNotNone(options.can_use_tool)
                    self.assertEqual(options.allowed_tools, TOOLS)
                    options = replace(
                        options, cli_path=CLI, cwd=CWD, permission_prompt_tool_name='stdio'
                    )
                    with ExitStack() as stack:
                        for guard in _forbidden_sdk_calls():
                            stack.enter_context(guard)
                        transport = SubprocessCLITransport(prompt='', options=options)
                        argv = as_sdk116(transport._build_command())
                        verdict = self.check(argv, expected=pinned(options.system_prompt, effort))
                    self.assertEqual(verdict['prompt_hash'], digest(trial_system_prompt(trial)))
                    self.assertEqual(verdict['reasoning'], effort)
                finally:
                    workspaces.cleanup('query-fixture', 1)

    # -- the evidence returned on success ------------------------------------------

    def test_accepted_command_reports_only_hashed_consistency_evidence(self):
        argv = command()
        verdict = self.check(argv)
        self.assertEqual(
            set(verdict),
            {
                'version',
                'verdict',
                'basis',
                'model',
                'reasoning',
                'prompt_hash',
                'tools',
                'argv_hash',
                'command_line_hash',
                'cli_path_hash',
                'cwd_hash',
                'settings_hash',
                'mcp_config_hash',
                'expected_hash',
                'creationflags',
                'coverage',
            },
        )
        self.assertEqual(
            (verdict['version'], verdict['verdict'], verdict['basis']),
            (1, 'pass', 'query_argument_consistency'),
        )
        self.assertEqual(
            (verdict['model'], verdict['reasoning'], verdict['prompt_hash'], verdict['tools']),
            (MODEL, 'medium', digest(PROMPT), TOOLS),
        )
        hashed = {
            'argv_hash': canonical(argv),
            'command_line_hash': subprocess.list2cmdline(argv),
            'cli_path_hash': CLI,
            'cwd_hash': CWD,
            'settings_hash': canonical({'fastMode': False, 'disableAllHooks': True}),
            'mcp_config_hash': canonical(MCP),
            'expected_hash': canonical(pinned()),
        }
        for field, source in hashed.items():
            self.assertEqual(verdict[field], digest(source))
        self.assertEqual(verdict['creationflags'], FLAGS)
        unknown = 'unknown'
        self.assertEqual(
            verdict['coverage'],
            {
                'os_boundary': unknown,
                'image': unknown,
                'provider_acceptance': unknown,
                'internal_reasoning': unknown,
            },
        )
        serialized = canonical(verdict)
        for secret in (PROMPT, CLI, CWD, '--system-prompt', '--settings', 'mcpServers'):
            self.assertNotIn(secret, serialized)

    def test_prompt_hash_is_exact_for_each_effort_and_awkward_text(self):
        prompts = (PROMPT, '', 'Line\n"quoted" \\末尾 😀\t')
        for effort in EFFORTS:
            for prompt in prompts:
                with self.subTest(effort=effort, prompt=prompt):
                    verdict = self.check(command(prompt, effort), expected=pinned(prompt, effort))
                    self.assertEqual(verdict['reasoning'], effort)
                    self.assertEqual(verdict['prompt_hash'], digest(prompt))

    # -- the process boundary -------------------------------------------------------

    def test_command_line_executable_cwd_and_flags_compare_exactly(self):
        raw = subprocess.list2cmdline(command())
        for override in (
            {'command_line': raw + ' '},
            {'command_line': raw.replace('--verbose', '--verbose ')},
            {'command_line': None},
            {'executable': CLI},
            {'executable': ''},
            {'cwd': CWD.lower()},
            {'cwd': 'D:\\other'},
            {'cwd': Path(CWD)},
            {'creationflags': FLAGS | 0x200},
            {'creationflags': FLAGS ^ 4},
            {'creationflags': True},
            {'creationflags': float(FLAGS)},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.check(**override)

    def test_cli_path_is_compared_without_case_or_dot_dot_folding(self):
        for cli in (
            CLI.lower(),
            r'C:\Trusted Tools\Claude\..\Claude\claude.exe',
            r'C:\foreign\claude.exe',
        ):
            with self.subTest(path=cli), self.assertRaises(ValueError):
                self.check([cli, *command()[1:]])

    def test_non_absolute_paths_fail_even_when_the_pin_names_them(self):
        for path in ('claude.exe', r'C:claude.exe', r'\claude.exe', '/usr/bin/claude'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.check([path, *command()[1:]], expected={**pinned(), 'cli_path': path})
            with self.subTest(cwd=path), self.assertRaises(ValueError):
                self.check(expected={**pinned(), 'cwd': path}, cwd=path)

    # -- flag grammar ---------------------------------------------------------------

    def test_any_changed_flag_value_breaks_the_pin(self):
        for flag, value in (
            ('--model', 'claude-other'),
            ('--effort', 'low'),
            ('--system-prompt', PROMPT + 'extra'),
            ('--tools', 'Read'),
            ('--allowedTools', ','.join(reversed(TOOLS))),
            ('--allowedTools', ','.join(TOOLS + ['Bash'])),
            ('--permission-mode', 'bypassPermissions'),
            ('--permission-prompt-tool', 'foreign'),
            ('--output-format', 'json'),
            ('--input-format', 'text'),
        ):
            with self.subTest(flag=flag, value=value), self.assertRaises(ValueError):
                self.check(with_flag_value(command(), flag, value))

    def test_extra_missing_or_swapped_flags_are_refused(self):
        appended = (
            ['--model', 'claude-other'],
            ['--effort', 'max'],
            ['--resume', 'session'],
            ['--fallback-model', 'other'],
            ['--thinking', 'adaptive'],
            ['--max-thinking-tokens', '8'],
            ['--include-partial-messages'],
            ['--include-hook-events'],
            ['--plugin-dir', 'private'],
            ['--append-system-prompt', 'override'],
            ['--system-prompt-file', 'private'],
            ['--continue'],
        )
        for extra in appended:
            with self.subTest(suffix=extra), self.assertRaises(ValueError):
                self.check(command() + extra)
        for position in (3, 20, 21, 22, 23, 24, 25, 26):
            shortened = command()
            del shortened[position]
            with self.subTest(missing=position), self.assertRaises(ValueError):
                self.check(shortened)
        # Swap the trailing '--effort <x>' pair with the '--input-format <y>' pair.
        swapped = command()
        swapped[-4:] = swapped[-2:] + swapped[-4:-2]
        self.assertRefused(swapped)

    def test_settings_must_be_the_closed_inline_object(self):
        for settings in (
            'settings.json',
            '{}',
            '[]',
            'null',
            '{',
            '{"fastMode":false,"disableAllHooks":true,"fastMode":false}',
            '{"fastMode":0,"disableAllHooks":true}',
            '{"fastMode":false,"disableAllHooks":1}',
            '{"fastMode":true,"disableAllHooks":true}',
            '{"fastMode":false,"disableAllHooks":false}',
            '{"fastMode":false,"disableAllHooks":true,"hooks":{}}',
            '{"fastMode":NaN,"disableAllHooks":true}',
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.check(with_flag_value(command(), '--settings', settings))

    def test_mcp_config_allows_only_the_two_inline_sdk_servers(self):
        candidates = [
            'mcp.json',
            '[]',
            'null',
            '{}',
            canonical({'mcpServers': {'fixture': MCP['mcpServers']['fixture']}}),
            canonical({**MCP, 'extra': True}),
            '{"mcpServers":{"fixture":{"type":"sdk","name":"fixture","name":"fixture"},"skill":{"type":"sdk","name":"skill"}}}',
            '{"mcpServers":{},"mcpServers":{}}',
        ]

        def with_server(name, descriptor):
            config = copy.deepcopy(MCP)
            config['mcpServers'][name] = descriptor
            return canonical(config)

        for descriptor in (
            {'type': 'http', 'url': 'https://external.invalid'},
            {'type': 'sdk', 'name': 'foreign'},
            {'type': 'sdk', 'name': 'skill', 'version': '1'},
            {'type': True, 'name': 'skill'},
            {'type': 'sdk', 'name': 'skill', 'instance': 'secret'},
        ):
            candidates.append(with_server('skill', descriptor))
        candidates.append(with_server('foreign', {'type': 'sdk', 'name': 'foreign'}))
        for config in candidates:
            with self.subTest(mcp=config), self.assertRaises(ValueError):
                self.check(with_flag_value(command(), '--mcp-config', config))

    def test_setting_sources_token_must_stay_empty(self):
        for token in (
            '--setting-sources=user',
            '--setting-sources=user,project',
            '--setting-sources',
            '--setting-sources= ',
        ):
            argv = command()
            argv[argv.index('--setting-sources=')] = token
            with self.subTest(token=token), self.assertRaises(ValueError):
                self.check(argv)

    # -- the pin itself -------------------------------------------------------------

    def test_pin_shape_types_and_tool_list_are_checked_strictly(self):
        changed_fields = (
            {'extra': True},
            {'version': True},
            {'version': 1.0},
            {'version': 2},
            {'reasoning': 'auto'},
            {'reasoning': True},
            {'model': ''},
            {'model': '--override'},
            {'prompt_hash': 'A' * 64},
            {'tools': tuple(TOOLS)},
            {'tools': list(reversed(TOOLS))},
            {'tools': TOOLS + ['Bash']},
        )
        bad_pins = [None, []]
        bad_pins += [{**pinned(), **change} for change in changed_fields]
        bad_pins += [without_key(pinned(), key) for key in pinned()]
        for pin in bad_pins:
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                self.check(expected=pin)

    # -- hostile input ----------------------------------------------------------------

    def test_bad_characters_and_non_string_argv_are_refused_not_repaired(self):
        for prompt in ('--model=other', '-p', 'nul\x00data'):
            with self.subTest(prompt=repr(prompt)), self.assertRaises(ValueError):
                self.check(command(prompt), expected=pinned(prompt))
        self.assertRefused(command('bad\ud800value'))
        malformed = (
            None,
            (),
            tuple(command()),
            [*command()[:-1], 1],
            [*command()[:-1], b'stream-json'],
        )
        for argv in malformed:
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                validate_query_dispatch(
                    argv,
                    command_line='',
                    executable=None,
                    cwd=CWD,
                    creationflags=FLAGS,
                    expected=pinned(),
                )
        self.assertRefused(command_line='raw\x00line')
        self.assertRefused(command_line='raw\ud800line')

    def test_length_limit_counts_utf16_code_units(self):
        # One emoji is two UTF-16 units, so the prompt is sized to land exactly on
        # the 32766 unit limit of a Windows command line.
        limit = 32766
        overhead = len(subprocess.list2cmdline(command('x'))) - 1
        prompt = '😀' + 'x' * (limit - overhead - 2)
        argv = command(prompt)
        self.assertEqual(len(subprocess.list2cmdline(argv).encode('utf-16-le')) // 2, limit)
        self.assertEqual(self.check(argv, expected=pinned(prompt))['prompt_hash'], digest(prompt))
        longer = prompt + 'x'
        self.assertRefused(command(longer), expected=pinned(longer))

    # -- isolation ----------------------------------------------------------------------

    def test_inputs_and_returned_evidence_do_not_share_state(self):
        argv, pin = command(), pinned()
        argv_copy, pin_copy = list(argv), copy.deepcopy(pin)
        verdict = self.check(argv, expected=pin)
        self.assertEqual(argv, argv_copy)
        self.assertEqual(pin, pin_copy)
        snapshot = copy.deepcopy(verdict)
        argv.clear()
        pin['tools'].clear()
        self.assertEqual(verdict, snapshot)
        verdict['tools'].clear()
        verdict['coverage'].clear()
        self.assertEqual(self.check(), snapshot)

    def test_validation_touches_no_file_socket_or_process(self):
        argv = command()
        blocked = (
            'builtins.open',
            'pathlib.Path.resolve',
            'pathlib.Path.read_text',
            'pathlib.Path.read_bytes',
            'subprocess.Popen',
            'subprocess.run',
            'anyio.open_process',
            'socket.create_connection',
        )
        with ExitStack() as stack:
            for target in blocked:
                stack.enter_context(
                    patch(target, side_effect=AssertionError('External access forbidden'))
                )
            self.assertEqual(self.check(argv)['basis'], 'query_argument_consistency')
            self.assertRefused(with_flag_value(argv, '--model', 'foreign'))


if __name__ == '__main__':
    unittest.main()
