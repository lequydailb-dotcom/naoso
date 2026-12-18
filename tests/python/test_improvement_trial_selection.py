"""Trial engine selection and CLI pinning, read strictly from synthetic files.

The settings file and the "binary" are inert scratch bytes. Running a process,
reading decrypted config or touching authentication is patched to fail, so a
test passes only if selection is derived from the files alone.
SelectionTests.setUp, write and pin are reused by test_improvement_binary_observation.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import ast
import contextlib
import io
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

TEST_ROOT = Path(tempfile.mkdtemp(prefix='trial-selection-'))
# Point every state location into scratch before NAOTA modules are imported.
SCRATCH_ENV_PATHS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAIN_PATH': 'brain',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'SOURCES_PATH': 'sources',
    'NAOTA_SESSIONS_DB': 'state/sessions.sqlite3',
}
for variable, relative in SCRATCH_ENV_PATHS.items():
    os.environ[variable] = str(TEST_ROOT / relative)

import improvement_claude as native

if importlib.util.find_spec('improvement_trial_selection'):
    import improvement_trial_selection as selection
else:
    selection = None

INERT_BINARY = b'synthetic inert runtime; never executable'
PROFILE_HASH = 'a' * 64
EXPECTED_SELECTION = {
    'provider': 'anthropic-cli',
    'model': 'claude-opus-5-5',
    'reasoning': 'medium',
    'auth_mode': 'subscription',
    'fast': False,
}
UNPARSEABLE_SETTINGS = (
    b'',
    b'{',
    b'[]',
    b'null',
    b'{}',
    b'{"model":{},"model":{}}',
    b'{"model":{"main":{"provider":"anthropic-cli","provider":"openai","model":"x"}}}',
    b'{"unrelated":NaN}',
    b'{"unrelated":Infinity}',
    b'{"unrelated":1e9999}',
    b'\xff',
)
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class StatOverride:
    """Wraps a real stat result and overrides selected fields."""

    def __init__(self, real, **fields):
        self.real = real
        self.__dict__.update(fields)

    def __getattr__(self, name):
        return getattr(self.real, name)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(selection, 'Strict host selection reader is not implemented')
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.settings = self.root / 'settings.json'
        self.binary = self.root / 'synthetic-claude.exe'
        self.binary.write_bytes(INERT_BINARY)
        self.digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        self.config = {
            'model': {
                'main': {'provider': 'anthropic-cli', 'model': 'claude-opus-5-5'},
                'reasoning': 'medium',
                'fast': False,
                'claude_auth': 'subscription',
            }
        }
        self.write()
        self.addCleanup(patch.stopall)
        verified = {(sys.platform, 'synthetic-version', self.digest, 'synthetic-sdk')}
        patch.object(native, 'VERIFIED_NATIVE_RUNTIMES', verified).start()
        patch.object(selection.importlib.metadata, 'version', return_value='synthetic-sdk').start()
        patch.object(native, 'profile_hash', return_value=PROFILE_HASH).start()
        patch(
            'subprocess.run',
            side_effect=AssertionError('No binary or authentication execution permitted'),
        ).start()
        patch(
            'config.read_settings',
            side_effect=AssertionError('No config fallback/decryption permitted'),
        ).start()

    def write(self, value=None):
        payload = self.config if value is None else value
        self.settings.write_text(json.dumps(payload), encoding='utf-8')

    def pin(self):
        return selection.create_pin(self.settings, self.binary)

    def read(self):
        return selection.read_selection(self.settings)

    def write_with_model_field(self, field, value):
        """Write a copy of the config with one model field changed."""
        changed = copy.deepcopy(self.config)
        changed['model'][field] = value
        self.write(changed)

    # Which settings become the selection --------------------------------------

    def test_selected_main_wins_over_explicit_different_legacy(self):
        self.config['model'].update(engine='openrouter', claude_model='other-legacy-model')
        self.write()
        self.assertEqual(self.read(), EXPECTED_SELECTION)

    def test_explicit_legacy_cli_is_preserved_without_default_model(self):
        for empty_main in (None, {}, {'provider': '', 'model': ''}):
            self.config['model'].update(
                main=empty_main, engine='cli', claude_model='explicit-legacy-alias'
            )
            self.write()
            self.assertEqual(self.read()['model'], 'explicit-legacy-alias')
        incomplete_legacy = (
            {'engine': 'cli'},
            {'engine': 'cli', 'claude_model': ''},
            {'claude_model': 'explicit-but-no-engine'},
            {'engine': 'openrouter', 'claude_model': 'model'},
        )
        for model_section in incomplete_legacy:
            self.write({'model': model_section})
            with self.assertRaises(ValueError):
                self.read()

    def test_partial_main_selection_cannot_fall_back(self):
        broken_mains = (
            {'provider': 'anthropic-cli', 'model': ''},
            {'provider': '', 'model': 'stray-model'},
            {'provider': 3, 'model': 'model'},
            [],
            'anthropic-cli',
        )
        for main in broken_mains:
            self.config['model'].update(main=main, engine='cli', claude_model='fallback-model')
            self.write()
            with self.assertRaises(ValueError):
                self.read()

    def test_only_documented_missing_defaults_are_applied(self):
        for field in ('reasoning', 'fast', 'claude_auth'):
            self.config['model'].pop(field)
        self.write()
        self.assertEqual(self.read(), {**EXPECTED_SELECTION, 'reasoning': 'off'})
        # The default 'off' is readable but not something a trial can pin.
        with self.assertRaises(ValueError):
            self.pin()

    def test_unsupported_options_are_preserved_then_rejected_without_mapping(self):
        unsupported = (
            ('reasoning', 'off'),
            ('reasoning', 'ultra'),
            ('reasoning', 'Medium'),
            ('reasoning', ' medium '),
            ('fast', True),
            ('claude_auth', 'api_key'),
        )
        for field, value in unsupported:
            self.write_with_model_field(field, value)
            selection_key = 'auth_mode' if field == 'claude_auth' else field
            self.assertEqual(self.read()[selection_key], value)
            with self.assertRaises(ValueError):
                self.pin()
        changed = copy.deepcopy(self.config)
        changed['model']['main']['provider'] = 'openai'
        self.write(changed)
        self.assertEqual(self.read()['provider'], 'openai')
        with self.assertRaises(ValueError):
            self.pin()

    def test_all_supported_reasoning_levels_are_kept_exact(self):
        for effort in ('low', 'medium', 'high', 'xhigh', 'max'):
            self.config['model']['reasoning'] = effort
            self.write()
            self.assertEqual(self.pin()['reasoning'], effort)

    def test_missing_malformed_duplicate_nonfinite_or_oversized_input_never_becomes_defaults(self):
        for content in UNPARSEABLE_SETTINGS:
            self.settings.write_bytes(content)
            with self.assertRaises(ValueError):
                self.read()
        self.settings.write_bytes(b' ' * (selection.MAX_SETTINGS_BYTES + 1))
        with self.assertRaises(ValueError):
            self.read()
        self.settings.unlink()
        with self.assertRaises(ValueError):
            self.read()

    def test_invalid_relevant_types_and_unknown_auth_are_rejected(self):
        bad_values = (
            ('reasoning', (None, False, 3, [], {})),
            ('fast', (None, 0, 1, 'false', [])),
            ('claude_auth', (None, '', 'unexpected', [], 1)),
        )
        for field, values in bad_values:
            for value in values:
                self.write_with_model_field(field, value)
                with self.assertRaises(ValueError):
                    self.read()

    # Hash and pin --------------------------------------------------------------

    def test_semantic_hash_ignores_unrelated_synthetic_secrets_but_detects_selection_drift(self):
        original_hash = selection.selection_hash(self.read())
        original_pin = self.pin()
        self.config['model']['anthropic_api_key'] = 'synthetic-unrelated-secret-a'
        self.config['auth'] = {'token': 'synthetic-unrelated-secret-b'}
        self.write()
        self.assertEqual(original_hash, selection.selection_hash(self.read()))
        self.assertEqual(original_pin, self.pin())
        for field, value in (('reasoning', 'high'), ('fast', True), ('claude_auth', 'api_key')):
            self.write_with_model_field(field, value)
            self.assertNotEqual(original_hash, selection.selection_hash(self.read()))
        changed = copy.deepcopy(self.config)
        changed['model']['main']['model'] = 'different-explicit-model'
        self.write(changed)
        self.assertNotEqual(original_hash, selection.selection_hash(self.read()))

    def test_closed_runtime_pin_uses_allowlisted_identity_without_executing_binary(self):
        pin = self.pin()
        self.assertEqual(
            pin,
            {
                'version': 1,
                'provider': 'anthropic-cli',
                'engine_id': 'claude-sdk',
                'model': 'claude-opus-5-5',
                'reasoning': 'medium',
                'cli_path': str(self.binary),
                'cli_hash': self.digest,
                'cli_version': 'synthetic-version',
                'sdk_version': 'synthetic-sdk',
                'profile_version': native.PROFILE_VERSION,
                'profile_hash': PROFILE_HASH,
            },
        )
        self.assertEqual(native.ClaudeTrialAdapter(pin).pin, pin)
        files_before = self.settings.read_bytes(), self.binary.read_bytes()
        self.pin()
        self.assertEqual(files_before, (self.settings.read_bytes(), self.binary.read_bytes()))

    def test_hash_rejects_extra_fields_and_does_not_accept_secret_material(self):
        with self.assertRaises(ValueError):
            selection.selection_hash(
                {**EXPECTED_SELECTION, 'synthetic_secret': 'never-output-this'}
            )
        with self.assertRaises(ValueError) as caught:
            self.settings.write_text('{"model":,"synthetic":"never-output-this"}', encoding='utf-8')
            self.read()
        self.assertNotIn('never-output-this', str(caught.exception))

    # Files changing under the reader -------------------------------------------

    def test_source_replacement_or_host_sharing_error_during_read_is_rejected(self):
        real_fstat = selection.os.fstat
        fstat_calls = 0

        def replace_settings_on_second_fstat(fd):
            nonlocal fstat_calls
            result = real_fstat(fd)
            fstat_calls += 1
            if fstat_calls == 2:
                replacement = self.root / 'alternate.json'
                replacement.write_text(json.dumps(self.config), encoding='utf-8')
                os.replace(replacement, self.settings)
            return result

        with patch.object(selection.os, 'fstat', side_effect=replace_settings_on_second_fstat):
            with self.assertRaises(ValueError):
                self.read()
        self.assertEqual(fstat_calls, 2)

    def test_same_content_path_identity_change_is_rejected_independently_of_host_sharing(self):
        real_lstat, real_fstat = selection.Path.lstat, selection.os.fstat
        fstat_calls, identity_swapped = 0, False

        def counting_fstat(descriptor):
            nonlocal fstat_calls
            fstat_calls += 1
            return real_fstat(descriptor)

        def lstat_with_new_inode(path, *args, **kwargs):
            nonlocal identity_swapped
            result = real_lstat(path, *args, **kwargs)
            if path == self.settings and fstat_calls == 2:
                identity_swapped = True
                return StatOverride(result, st_ino=result.st_ino + 1)
            return result

        with (
            patch.object(selection.os, 'fstat', counting_fstat),
            patch.object(selection.Path, 'lstat', lstat_with_new_inode),
        ):
            with self.assertRaisesRegex(ValueError, 'source_changed'):
                self.read()
        self.assertTrue(identity_swapped)

    def test_settings_mutation_while_capturing_pin_is_rejected(self):
        def profile_that_edits_settings():
            self.config['model']['reasoning'] = 'high'
            self.write()
            return PROFILE_HASH

        with patch.object(native, 'profile_hash', side_effect=profile_that_edits_settings):
            with self.assertRaises(ValueError):
                self.pin()

    def test_binary_mutation_while_capturing_pin_is_rejected(self):
        def profile_that_edits_binary():
            self.binary.write_bytes(b'changed inert runtime')
            return PROFILE_HASH

        with patch.object(native, 'profile_hash', side_effect=profile_that_edits_binary):
            with self.assertRaises(ValueError):
                self.pin()

    def test_profile_or_sdk_drift_during_capture_is_rejected(self):
        with patch.object(native, 'profile_hash', side_effect=[PROFILE_HASH, 'b' * 64]):
            with self.assertRaises(ValueError):
                self.pin()
        with patch.object(
            selection.importlib.metadata, 'version', side_effect=['synthetic-sdk', 'changed-sdk']
        ):
            with self.assertRaises(ValueError):
                self.pin()

    def test_last_profile_check_cannot_hide_later_config_or_binary_mutation(self):
        for edited in (self.settings, self.binary):
            self.write()
            self.binary.write_bytes(INERT_BINARY)
            profile_calls = 0

            def edit_on_second_profile():
                nonlocal profile_calls
                profile_calls += 1
                if profile_calls == 2:
                    if edited == self.settings:
                        self.write_with_model_field('reasoning', 'high')
                    else:
                        edited.write_bytes(b'changed inert runtime')
                return PROFILE_HASH

            with patch.object(native, 'profile_hash', side_effect=edit_on_second_profile):
                with self.assertRaises(ValueError):
                    self.pin()

    # Which binaries can be pinned ----------------------------------------------

    def test_unknown_ambiguous_missing_sdk_and_changed_binary_are_blocked(self):
        with patch.object(native, 'VERIFIED_NATIVE_RUNTIMES', set()):
            with self.assertRaises(ValueError):
                self.pin()
        two_versions = {
            (sys.platform, version, self.digest, 'synthetic-sdk') for version in ('one', 'two')
        }
        with patch.object(native, 'VERIFIED_NATIVE_RUNTIMES', two_versions):
            with self.assertRaises(ValueError):
                self.pin()
        with patch.object(
            selection.importlib.metadata,
            'version',
            side_effect=selection.importlib.metadata.PackageNotFoundError,
        ):
            with self.assertRaises(ValueError):
                self.pin()
        self.binary.write_bytes(b'unverified replacement')
        with self.assertRaises(ValueError):
            self.pin()

    def test_relative_missing_and_directory_binary_paths_are_rejected(self):
        for location in (Path('relative-claude.exe'), self.root / 'missing.exe', self.root):
            with self.assertRaises(ValueError):
                selection.create_pin(self.settings, location)

    def test_reparse_sources_and_ancestors_are_rejected_without_following(self):
        # Fake the stat flag of a Windows junction; creating a real one needs privileges.
        real_lstat = selection.Path.lstat
        for target in (self.settings, self.root, self.binary):

            def lstat_marking_target(path, *args, **kwargs):
                result = real_lstat(path, *args, **kwargs)
                if path == target:
                    return StatOverride(result, st_file_attributes=FILE_ATTRIBUTE_REPARSE_POINT)
                return result

            with patch.object(selection.Path, 'lstat', lstat_marking_target):
                with self.assertRaises(ValueError):
                    self.pin()


SDK_ENV_ROOTS = {
    'APPDATA': 'appdata',
    'LOCALAPPDATA': 'local',
    'ProgramFiles': 'programs',
    'ProgramFiles(x86)': 'programs86',
    'ProgramData': 'programdata',
    'NVM_HOME': 'nvm',
    'NVM_SYMLINK': 'nvm-link',
}


class SDKResolverTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            callable(getattr(selection, 'resolve_sdk_cli', None)),
            'Read-only ordinary SDK CLI resolver is not implemented',
        )
        import claude_cli
        import claude_sdk_engine

        self.cli, self.sdk = claude_cli, claude_sdk_engine
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        # Three candidate CLIs: on PATH, remembered from before, and in an extra folder.
        self.current = self.executable('current')
        self.old = self.executable('old')
        self.extra = self.executable('.local/bin')
        self.addCleanup(patch.stopall)
        environment = {
            'NAOTA_STATE_DIR': str(self.state),
            'NAOTA_CLAUDE_CLI': '',
            'NAOTA_CLAUDE_BIN': str(self.old),
            'PATH': str(self.current.parent),
            'PATHEXT': '.EXE',
            'HOME': str(self.root),
            'USERPROFILE': str(self.root),
        }
        environment.update(
            {name: str(self.root / folder) for name, folder in SDK_ENV_ROOTS.items()}
        )
        patch.dict(os.environ, environment).start()
        patch.object(self.cli, '_BIN_NHO', {'data': None}).start()
        for blocked in ('subprocess.run', 'subprocess.Popen'):
            patch(blocked, side_effect=AssertionError('No native execution permitted')).start()
        patch(
            'config.read_settings', side_effect=AssertionError('No decrypted settings permitted')
        ).start()

    def executable(self, directory):
        location = self.root / directory / ('claude.exe' if os.name == 'nt' else 'claude')
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_bytes(b'inert synthetic executable; never execute')
        location.chmod(0o700)
        return location

    def resolve(self):
        return selection.resolve_sdk_cli(self.cli, self.sdk, self.state)

    def remembered_file(self, binary=None):
        remembered = self.state / 'bin_paths.json'
        if binary is not None:
            remembered.write_text(json.dumps({'claude': str(binary)}), encoding='utf-8')
        return remembered

    def hide_path_and_extra(self):
        os.environ['PATH'] = str(self.root / 'empty')
        self.extra.unlink()

    def plain_fork(self):
        """Run only the CLI-path branch of ClaudeSDK._options, lifted from the real source.

        No engine, SDK options, prompt or auth code is built; the branch sees an
        empty cli_path and reports which binary the ordinary engine would pick.
        """
        source_path = SERVER / 'claude_sdk_engine.py'
        tree = ast.parse(source_path.read_bytes())
        sdk_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == 'ClaudeSDK'
        )
        options_method = next(
            node
            for node in sdk_class.body
            if isinstance(node, ast.FunctionDef) and node.name == '_options'
        )
        branch_test = ast.dump(ast.parse("'cli_path' in fields", mode='eval').body)
        branch = next(
            node
            for node in options_method.body
            if isinstance(node, ast.If) and ast.dump(node.test) == branch_test
        )
        namespace = {'fields': {'cli_path': None}, 'kw': {}, 'os': os}
        with contextlib.redirect_stderr(io.StringIO()):
            exec(
                compile(ast.Module(body=[branch], type_ignores=[]), str(source_path), 'exec'),
                namespace,
            )
        return Path(namespace['kw']['cli_path']) if 'cli_path' in namespace['kw'] else None

    def replacing_in_cli_source(self, old, new):
        """A _read_stable stand-in that edits claude_cli.py as the resolver reads it."""
        real_read = selection._read_stable

        def read(path, limit, **kwargs):
            content, identity = real_read(path, limit, **kwargs)
            if Path(path).name == 'claude_cli.py':
                content = content.replace(old, new)
            return content, identity

        return read

    # Resolution order ----------------------------------------------------------

    def test_current_path_wins_over_remembered_and_other_finder_override_without_writes(self):
        remembered = self.remembered_file(self.old)
        content_before = remembered.read_bytes()
        self.assertEqual(self.resolve(), self.current)
        self.assertIsNone(self.cli._BIN_NHO['data'])
        self.assertEqual(remembered.read_bytes(), content_before)
        self.assertEqual(self.plain_fork(), self.current)

    def test_sdk_override_wins_and_invalid_override_never_falls_back(self):
        os.environ['NAOTA_CLAUDE_CLI'] = '  ' + str(self.old) + '  '
        self.assertEqual(self.resolve(), self.old)
        self.assertEqual(self.plain_fork(), self.old)
        unusable_overrides = (
            str(self.root / 'missing.exe'),
            'relative.exe',
            str(self.root / '_bundled' / 'claude.exe'),
        )
        for override in unusable_overrides:
            os.environ['NAOTA_CLAUDE_CLI'] = override
            with self.assertRaises(ValueError):
                self.resolve()

    def test_real_extra_directories_precede_remembered_cache(self):
        os.environ['PATH'] = str(self.root / 'empty')
        self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
        self.assertEqual(self.resolve(), self.extra)
        self.assertEqual(self.cli._BIN_NHO['data'], {'claude': str(self.old)})
        self.assertFalse(self.remembered_file().exists())
        self.assertEqual(self.plain_fork(), self.extra)

    def test_loaded_cache_wins_over_different_disk_without_cache_mutation(self):
        self.hide_path_and_extra()
        self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
        remembered = self.remembered_file(self.current)
        content_before = remembered.read_bytes()
        self.assertEqual(self.resolve(), self.old)
        self.assertEqual(self.plain_fork(), self.old)
        self.assertEqual(remembered.read_bytes(), content_before)

    def test_cold_cache_is_read_without_loading_it_and_unresolved_has_no_sdk_fallback(self):
        self.hide_path_and_extra()
        remembered = self.remembered_file(self.old)
        self.assertEqual(self.resolve(), self.old)
        self.assertIsNone(self.cli._BIN_NHO['data'])
        self.assertEqual(self.plain_fork(), self.old)
        self.cli._BIN_NHO['data'] = None
        remembered.unlink()
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.resolve()
        self.assertIsNone(self.cli._BIN_NHO['data'])
        self.assertFalse(remembered.exists())

    def test_cold_malformed_or_dead_remembered_file_is_unavailable_without_writes(self):
        self.hide_path_and_extra()
        remembered = self.remembered_file()
        unusable_contents = (
            b'{',
            b'{"claude":"missing"}',
            b'{"claude":3}',
            b'{"claude":"one","claude":"two"}',
        )
        for content in unusable_contents:
            remembered.write_bytes(content)
            with self.assertRaises(ValueError):
                self.resolve()
            self.assertIsNone(self.cli._BIN_NHO['data'])
            self.assertEqual(remembered.read_bytes(), content)

    def test_unknown_current_binary_cannot_choose_old_allowlisted_binary(self):
        self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
        resolved = self.resolve()
        self.assertEqual(resolved, self.current)
        settings = self.root / 'settings.json'
        model_section = {
            'main': {'provider': 'anthropic-cli', 'model': 'selected'},
            'reasoning': 'medium',
            'claude_auth': 'subscription',
            'fast': False,
        }
        settings.write_text(json.dumps({'model': model_section}), encoding='utf-8')
        self.old.write_bytes(b'different old inert allowlisted executable')
        old_digest = hashlib.sha256(self.old.read_bytes()).hexdigest()
        with (
            patch.object(
                native, 'VERIFIED_NATIVE_RUNTIMES', {(sys.platform, 'old', old_digest, 'sdk')}
            ),
            patch.object(selection.importlib.metadata, 'version', return_value='sdk'),
        ):
            with self.assertRaisesRegex(ValueError, 'runtime_unverified'):
                selection.create_pin(settings, resolved)

    # Discovery code must be the real, unmodified one ---------------------------

    def test_concrete_loaded_modules_and_unmodified_runtime_discovery_required(self):
        with self.assertRaises(ValueError):
            selection.resolve_sdk_cli(types.ModuleType('claude_cli'), self.sdk, self.state)
        with patch.object(self.cli, '_THU_MUC_BIN_THEM', (str(self.old.parent),)):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        with patch.object(self.cli, 'tim_binary', lambda name: str(self.old)):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        with patch.object(self.sdk.ClaudeSDK, '_options', lambda self: {'cli_path': str(self.old)}):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        with self.assertRaises(ValueError):
            selection.resolve_sdk_cli(self.cli, self.sdk, self.root / 'different-state')

    def test_source_runtime_disagreement_cannot_claim_actual_ordinary_priority(self):
        # Swapping the two which() calls reverses search priority in source only.
        swapped_priority = self.replacing_in_cli_source(
            b'hit = shutil.which(ten) or shutil.which(ten, path=_duong_dan_tim_binary())',
            b'hit = shutil.which(ten, path=_duong_dan_tim_binary()) or shutil.which(ten)',
        )
        with patch.object(selection, '_read_stable', side_effect=swapped_priority):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()

    def test_missing_discovery_source_constant_returns_a_safe_unavailable_error(self):
        constant_removed = self.replacing_in_cli_source(
            b"_BIN_NHO_FILE = 'bin_paths.json'", b'# absent discovery constant'
        )
        with patch.object(selection, '_read_stable', side_effect=constant_removed):
            with self.assertRaisesRegex(ValueError, 'trial_selection_discovery_unavailable'):
                self.resolve()

    # State changing between the two resolution passes --------------------------

    def test_current_binary_replacement_between_resolution_passes_is_rejected(self):
        real_guard = selection._discovery_guard
        guard_calls = 0

        def replace_binary_before_second_pass(*args):
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls == 2:
                self.current.write_bytes(b'changed inert executable')
            return real_guard(*args)

        with patch.object(
            selection, '_discovery_guard', side_effect=replace_binary_before_second_pass
        ):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        self.assertEqual(guard_calls, 2)

    def test_loaded_cache_and_environment_change_between_passes_is_rejected(self):
        real_guard = selection._discovery_guard
        changes = (
            lambda: os.environ.__setitem__('NAOTA_CLAUDE_CLI', str(self.current)),
            lambda: self.cli._BIN_NHO.__setitem__('data', {'claude': str(self.current)}),
        )
        for apply_change in changes:
            os.environ['NAOTA_CLAUDE_CLI'] = ''
            os.environ['PATH'] = str(self.root / 'empty')
            self.extra.unlink(missing_ok=True)
            self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
            guard_calls = 0

            def change_before_second_pass(*args):
                nonlocal guard_calls
                guard_calls += 1
                if guard_calls == 2:
                    apply_change()
                return real_guard(*args)

            with patch.object(selection, '_discovery_guard', side_effect=change_before_second_pass):
                with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                    self.resolve()


if __name__ == '__main__':
    unittest.main()
