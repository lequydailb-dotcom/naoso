"""Host model selection and native runtime pins, read from made-up files only.

Nothing here runs the CLI, signs in or calls a model: ``subprocess`` and the
settings decryptor are patched to fail loudly if anything tries.

test_improvement_binary_observation binds ``SelectionTests.setUp``, ``write``
and ``pin`` onto its own class, so those three may only use module helpers and
the attributes setUp creates.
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
ISOLATED_PATHS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAIN_PATH', 'brain'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'state/sessions.sqlite3'),
)
for variable, relative in ISOLATED_PATHS:
    os.environ[variable] = str(TEST_ROOT / relative)

import improvement_claude as native

if importlib.util.find_spec('improvement_trial_selection'):
    import improvement_trial_selection as selection
else:
    selection = None

INERT_BINARY = b'synthetic inert runtime; never executable'
PROFILE = 'a' * 64
SUPPORTED_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
BROKEN_SETTINGS_FILES = (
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
# Values that look selectable but have no exact native meaning.
UNMAPPED_OPTIONS = (
    ('reasoning', 'off'),
    ('reasoning', 'ultra'),
    ('reasoning', 'Medium'),
    ('reasoning', ' medium '),
    ('fast', True),
    ('claude_auth', 'api_key'),
)
WRONG_TYPED_OPTIONS = (
    ('reasoning', (None, False, 3, [], {})),
    ('fast', (None, 0, 1, 'false', [])),
    ('claude_auth', (None, '', 'unexpected', [], 1)),
)
# Rewrites of claude_cli.py the resolver must notice as changed discovery.
REORDERED_WHICH = (
    b'hit = shutil.which(ten) or shutil.which(ten, path=_duong_dan_tim_binary())',
    b'hit = shutil.which(ten, path=_duong_dan_tim_binary()) or shutil.which(ten)',
)
DROPPED_CONSTANT = (b"_BIN_NHO_FILE = 'bin_paths.json'", b'# absent discovery constant')


def default_config():
    return {
        'model': {
            'main': {'provider': 'anthropic-cli', 'model': 'claude-opus-5-5'},
            'reasoning': 'medium',
            'fast': False,
            'claude_auth': 'subscription',
        }
    }


def start_patch(patcher):
    """Start a patcher; the owning test stops all of them with patch.stopall."""
    patcher.start()


def forbidden(message):
    return AssertionError(message)


def source_rewriter(read_stable, old, new):
    """A ``_read_stable`` stand-in that edits claude_cli.py on the way through."""

    def read(path, limit, **kwargs):
        raw, identity = read_stable(path, limit, **kwargs)
        if Path(path).name == 'claude_cli.py':
            raw = raw.replace(old, new)
        return raw, identity

    return read


def nth_call_hook(original, number, action):
    """Wrap ``original`` so ``action`` runs just before its ``number``-th call.

    The returned wrapper exposes ``calls`` so a test can check how often it ran.
    """

    def wrapper(*args):
        wrapper.calls += 1
        if wrapper.calls == number:
            action()
        return original(*args)

    wrapper.calls = 0
    return wrapper


class StatWrapper:
    """Proxy a stat result, overriding only the attributes given."""

    def __init__(self, real, **overrides):
        self.real = real
        for name, value in overrides.items():
            setattr(self, name, value)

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
        self.config = default_config()
        self.write()
        self.addCleanup(patch.stopall)
        allowlisted = {(sys.platform, 'synthetic-version', self.digest, 'synthetic-sdk')}
        start_patch(patch.object(native, 'VERIFIED_NATIVE_RUNTIMES', allowlisted))
        start_patch(
            patch.object(selection.importlib.metadata, 'version', return_value='synthetic-sdk')
        )
        start_patch(patch.object(native, 'profile_hash', return_value=PROFILE))
        start_patch(
            patch(
                'subprocess.run',
                side_effect=forbidden('No binary or authentication execution permitted'),
            )
        )
        start_patch(
            patch(
                'config.read_settings',
                side_effect=forbidden('No config fallback/decryption permitted'),
            )
        )

    def write(self, value=None):
        document = self.config if value is None else value
        self.settings.write_text(json.dumps(document), encoding='utf-8')

    def expected(self):
        return dict(
            provider='anthropic-cli',
            model='claude-opus-5-5',
            reasoning='medium',
            auth_mode='subscription',
            fast=False,
        )

    def pin(self):
        return selection.create_pin(self.settings, self.binary)

    def write_changed(self, field, value):
        """Write a copy of the config with one ``model`` field replaced."""
        edited = copy.deepcopy(self.config)
        edited['model'][field] = value
        self.write(edited)

    def write_main_model(self, model):
        edited = copy.deepcopy(self.config)
        edited['model']['main']['model'] = model
        self.write(edited)

    def selected(self):
        return selection.read_selection(self.settings)

    def selected_hash(self):
        return selection.selection_hash(self.selected())

    def test_main_choice_beats_a_different_explicit_legacy_engine(self):
        self.config['model'].update(engine='openrouter', claude_model='other-legacy-model')
        self.write()
        self.assertEqual(self.selected(), self.expected())

    def test_explicit_legacy_cli_model_is_used_only_when_fully_given(self):
        for empty_main in (None, {}, {'provider': '', 'model': ''}):
            self.config['model'].update(
                main=empty_main, engine='cli', claude_model='explicit-legacy-alias'
            )
            self.write()
            self.assertEqual(self.selected()['model'], 'explicit-legacy-alias')
        incomplete_legacy = (
            {'engine': 'cli'},
            {'engine': 'cli', 'claude_model': ''},
            {'claude_model': 'explicit-but-no-engine'},
            {'engine': 'openrouter', 'claude_model': 'model'},
        )
        for model_section in incomplete_legacy:
            self.write({'model': model_section})
            with self.assertRaises(ValueError):
                selection.read_selection(self.settings)

    def test_half_filled_main_choice_never_falls_back_to_legacy(self):
        half_filled = (
            {'provider': 'anthropic-cli', 'model': ''},
            {'provider': '', 'model': 'stray-model'},
            {'provider': 3, 'model': 'model'},
            [],
            'anthropic-cli',
        )
        for main in half_filled:
            self.config['model'].update(main=main, engine='cli', claude_model='fallback-model')
            self.write()
            with self.assertRaises(ValueError):
                selection.read_selection(self.settings)

    def test_absent_options_get_only_their_documented_defaults(self):
        for optional in ('reasoning', 'fast', 'claude_auth'):
            del self.config['model'][optional]
        self.write()
        self.assertEqual(self.selected(), {**self.expected(), 'reasoning': 'off'})
        with self.assertRaises(ValueError):
            self.pin()

    def test_selection_hash_ignores_stray_secrets_but_moves_with_real_choices(self):
        initial_hash = self.selected_hash()
        initial_pin = self.pin()
        self.config['model']['anthropic_api_key'] = 'synthetic-unrelated-secret-a'
        self.config['auth'] = {'token': 'synthetic-unrelated-secret-b'}
        self.write()
        self.assertEqual(initial_hash, self.selected_hash())
        self.assertEqual(initial_pin, self.pin())
        for field, value in (('reasoning', 'high'), ('fast', True), ('claude_auth', 'api_key')):
            self.write_changed(field, value)
            self.assertNotEqual(initial_hash, self.selected_hash())
        self.write_main_model('different-explicit-model')
        self.assertNotEqual(initial_hash, self.selected_hash())

    def test_pin_names_the_allowlisted_runtime_and_never_runs_or_edits_files(self):
        expected_pin = {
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
            'profile_hash': PROFILE,
        }
        pin = self.pin()
        self.assertEqual(pin, expected_pin)
        self.assertEqual(native.ClaudeTrialAdapter(pin).pin, pin)
        files_before = self.settings.read_bytes(), self.binary.read_bytes()
        self.pin()
        self.assertEqual(files_before, (self.settings.read_bytes(), self.binary.read_bytes()))

    def test_unmapped_options_are_reported_as_written_and_then_refused(self):
        for field, value in UNMAPPED_OPTIONS:
            self.write_changed(field, value)
            reported_as = 'auth_mode' if field == 'claude_auth' else field
            self.assertEqual(self.selected()[reported_as], value)
            with self.assertRaises(ValueError):
                self.pin()
        edited = copy.deepcopy(self.config)
        edited['model']['main']['provider'] = 'openai'
        self.write(edited)
        self.assertEqual(self.selected()['provider'], 'openai')
        with self.assertRaises(ValueError):
            self.pin()

    def test_every_supported_effort_reaches_the_pin_unchanged(self):
        for effort in SUPPORTED_EFFORTS:
            self.config['model']['reasoning'] = effort
            self.write()
            self.assertEqual(self.pin()['reasoning'], effort)

    def test_unreadable_settings_are_errors_and_never_silent_defaults(self):
        for broken in BROKEN_SETTINGS_FILES:
            self.settings.write_bytes(broken)
            with self.assertRaises(ValueError):
                selection.read_selection(self.settings)
        self.settings.write_bytes(b' ' * (selection.MAX_SETTINGS_BYTES + 1))
        with self.assertRaises(ValueError):
            selection.read_selection(self.settings)
        self.settings.unlink()
        with self.assertRaises(ValueError):
            selection.read_selection(self.settings)

    def test_wrong_value_types_and_unknown_auth_mode_are_refused(self):
        for field, bad_values in WRONG_TYPED_OPTIONS:
            for bad in bad_values:
                self.write_changed(field, bad)
                with self.assertRaises(ValueError):
                    selection.read_selection(self.settings)

    def test_file_swapped_in_during_the_read_is_detected(self):
        def swap_in_copy():
            replacement = self.root / 'alternate.json'
            replacement.write_text(json.dumps(self.config), encoding='utf-8')
            os.replace(replacement, self.settings)

        real_fstat = selection.os.fstat

        def fstat_then_swap(descriptor):
            stat_result = real_fstat(descriptor)
            fstat_then_swap.calls += 1
            if fstat_then_swap.calls == 2:
                swap_in_copy()
            return stat_result

        fstat_then_swap.calls = 0
        with patch.object(selection.os, 'fstat', side_effect=fstat_then_swap):
            with self.assertRaises(ValueError):
                selection.read_selection(self.settings)
        self.assertEqual(fstat_then_swap.calls, 2)

    def test_changed_path_identity_with_identical_bytes_is_detected(self):
        real_lstat = selection.Path.lstat
        real_fstat = selection.os.fstat
        seen = {'opened_stats': 0, 'faked': False}

        def counting_fstat(descriptor):
            seen['opened_stats'] += 1
            return real_fstat(descriptor)

        def lstat_with_new_inode(path, *args, **kwargs):
            real = real_lstat(path, *args, **kwargs)
            if path == self.settings and seen['opened_stats'] == 2:
                seen['faked'] = True
                return StatWrapper(real, st_ino=real.st_ino + 1)
            return real

        with (
            patch.object(selection.os, 'fstat', counting_fstat),
            patch.object(selection.Path, 'lstat', lstat_with_new_inode),
        ):
            with self.assertRaisesRegex(ValueError, 'source_changed'):
                selection.read_selection(self.settings)
        self.assertTrue(seen['faked'])

    def test_settings_edited_while_the_pin_is_taken_are_detected(self):
        def edit_settings_midway():
            self.config['model']['reasoning'] = 'high'
            self.write()
            return PROFILE

        with patch.object(native, 'profile_hash', side_effect=edit_settings_midway):
            with self.assertRaises(ValueError):
                self.pin()

    def test_binary_edited_while_the_pin_is_taken_is_detected(self):
        def edit_binary_midway():
            self.binary.write_bytes(b'changed inert runtime')
            return PROFILE

        with patch.object(native, 'profile_hash', side_effect=edit_binary_midway):
            with self.assertRaises(ValueError):
                self.pin()

    def test_profile_or_sdk_version_moving_between_reads_is_detected(self):
        with patch.object(native, 'profile_hash', side_effect=[PROFILE, 'b' * 64]):
            with self.assertRaises(ValueError):
                self.pin()
        with patch.object(
            selection.importlib.metadata, 'version', side_effect=['synthetic-sdk', 'changed-sdk']
        ):
            with self.assertRaises(ValueError):
                self.pin()

    def test_edit_made_during_the_final_profile_check_is_still_caught(self):
        for edited_source in (self.settings, self.binary):
            self.write()
            self.binary.write_bytes(INERT_BINARY)

            def edit_source():
                if edited_source == self.settings:
                    self.write_changed('reasoning', 'high')
                else:
                    edited_source.write_bytes(b'changed inert runtime')

            def profile_after_second_call():
                profile_after_second_call.calls += 1
                if profile_after_second_call.calls == 2:
                    edit_source()
                return PROFILE

            profile_after_second_call.calls = 0
            with patch.object(native, 'profile_hash', side_effect=profile_after_second_call):
                with self.assertRaises(ValueError):
                    self.pin()

    def test_unlisted_ambiguous_sdkless_or_replaced_runtime_cannot_be_pinned(self):
        with patch.object(native, 'VERIFIED_NATIVE_RUNTIMES', set()):
            with self.assertRaises(ValueError):
                self.pin()
        two_versions = {
            (sys.platform, version, self.digest, 'synthetic-sdk') for version in ('one', 'two')
        }
        with patch.object(native, 'VERIFIED_NATIVE_RUNTIMES', two_versions):
            with self.assertRaises(ValueError):
                self.pin()
        metadata = selection.importlib.metadata
        with patch.object(metadata, 'version', side_effect=metadata.PackageNotFoundError):
            with self.assertRaises(ValueError):
                self.pin()
        self.binary.write_bytes(b'unverified replacement')
        with self.assertRaises(ValueError):
            self.pin()

    def test_binary_path_must_be_absolute_existing_and_a_file(self):
        for bad_path in (Path('relative-claude.exe'), self.root / 'missing.exe', self.root):
            with self.assertRaises(ValueError):
                selection.create_pin(self.settings, bad_path)

    def test_reparse_point_on_a_source_or_parent_folder_is_refused(self):
        # Fake the Windows reparse attribute so no real junction (and no admin right) is needed.
        real_lstat = selection.Path.lstat
        for flagged in (self.settings, self.root, self.binary):

            def lstat_marking_reparse(path, *args, **kwargs):
                real = real_lstat(path, *args, **kwargs)
                if path != flagged:
                    return real
                return StatWrapper(real, st_file_attributes=0x400)

            with patch.object(selection.Path, 'lstat', lstat_marking_reparse):
                with self.assertRaises(ValueError):
                    self.pin()

    def test_hash_refuses_extra_fields_and_errors_never_quote_the_file(self):
        with self.assertRaises(ValueError):
            selection.selection_hash({**self.expected(), 'synthetic_secret': 'never-output-this'})
        with self.assertRaises(ValueError) as caught:
            self.settings.write_text('{"model":,"synthetic":"never-output-this"}', encoding='utf-8')
            selection.read_selection(self.settings)
        self.assertNotIn('never-output-this', str(caught.exception))


def sandbox_environment(root, state, old_binary, current_binary):
    """Every variable the CLI finder reads, pointed inside the temp folder."""
    return {
        'NAOTA_STATE_DIR': str(state),
        'NAOTA_CLAUDE_CLI': '',
        'NAOTA_CLAUDE_BIN': str(old_binary),
        'PATH': str(current_binary.parent),
        'PATHEXT': '.EXE',
        'HOME': str(root),
        'USERPROFILE': str(root),
        'APPDATA': str(root / 'appdata'),
        'LOCALAPPDATA': str(root / 'local'),
        'ProgramFiles': str(root / 'programs'),
        'ProgramFiles(x86)': str(root / 'programs86'),
        'ProgramData': str(root / 'programdata'),
        'NVM_HOME': str(root / 'nvm'),
        'NVM_SYMLINK': str(root / 'nvm-link'),
    }


def find_cli_branch(source):
    """Locate the ``if 'cli_path' in fields:`` block inside ClaudeSDK._options."""
    module = ast.parse(source)
    wanted_test = ast.dump(ast.parse("'cli_path' in fields", mode='eval').body)
    sdk_class = next(
        node for node in module.body if isinstance(node, ast.ClassDef) and node.name == 'ClaudeSDK'
    )
    options = next(
        node
        for node in sdk_class.body
        if isinstance(node, ast.FunctionDef) and node.name == '_options'
    )
    return next(
        node
        for node in options.body
        if isinstance(node, ast.If) and ast.dump(node.test) == wanted_test
    )


class SDKResolverTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            callable(getattr(selection, 'resolve_sdk_cli', None)),
            'Read-only ordinary SDK CLI resolver is not implemented',
        )
        import claude_cli
        import claude_sdk_engine

        self.cli = claude_cli
        self.sdk = claude_sdk_engine
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.current = self.executable('current')
        self.old = self.executable('old')
        self.extra = self.executable('.local/bin')
        self.remembered = self.state / 'bin_paths.json'
        self.addCleanup(patch.stopall)
        environment = sandbox_environment(self.root, self.state, self.old, self.current)
        start_patch(patch.dict(os.environ, environment))
        start_patch(patch.object(self.cli, '_BIN_NHO', {'data': None}))
        start_patch(patch('subprocess.run', side_effect=forbidden('No native execution permitted')))
        start_patch(
            patch('subprocess.Popen', side_effect=forbidden('No native execution permitted'))
        )
        start_patch(
            patch(
                'config.read_settings',
                side_effect=forbidden('No decrypted settings permitted'),
            )
        )

    def executable(self, directory):
        filename = 'claude.exe' if os.name == 'nt' else 'claude'
        path = self.root / directory / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'inert synthetic executable; never execute')
        path.chmod(0o700)
        return path

    def resolve(self):
        return selection.resolve_sdk_cli(self.cli, self.sdk, self.state)

    def memory(self):
        """What claude_cli currently holds in its in-process path cache."""
        return self.cli._BIN_NHO['data']

    def hide_path_and_extra(self, *, drop_extra=True):
        os.environ['PATH'] = str(self.root / 'empty')
        if drop_extra:
            self.extra.unlink()

    def remember_on_disk(self, binary):
        self.remembered.write_text(json.dumps({'claude': str(binary)}), encoding='utf-8')
        return self.remembered.read_bytes()

    def ordinary_branch(self):
        # Execute only the CLI-path branch of the real ClaudeSDK._options, so the
        # test sees what an ordinary turn would pick without building an engine.
        engine_file = SERVER / 'claude_sdk_engine.py'
        branch = find_cli_branch(engine_file.read_bytes())
        scope = {'fields': {'cli_path': None}, 'kw': {}, 'os': os}
        code = compile(ast.Module(body=[branch], type_ignores=[]), str(engine_file), 'exec')
        with contextlib.redirect_stderr(io.StringIO()):
            exec(code, scope)
        chosen = scope['kw'].get('cli_path') if 'cli_path' in scope['kw'] else None
        return None if chosen is None and 'cli_path' not in scope['kw'] else Path(chosen)

    def test_current_path_wins_over_remembered_and_other_finder_override_without_writes(self):
        disk_bytes = self.remember_on_disk(self.old)
        self.assertEqual(self.resolve(), self.current)
        self.assertIsNone(self.memory())
        self.assertEqual(self.remembered.read_bytes(), disk_bytes)
        self.assertEqual(self.ordinary_branch(), self.current)

    def test_sdk_override_wins_and_invalid_override_never_falls_back(self):
        os.environ['NAOTA_CLAUDE_CLI'] = '  ' + str(self.old) + '  '
        self.assertEqual(self.resolve(), self.old)
        self.assertEqual(self.ordinary_branch(), self.old)
        bad_overrides = (
            str(self.root / 'missing.exe'),
            'relative.exe',
            str(self.root / '_bundled' / 'claude.exe'),
        )
        for override in bad_overrides:
            os.environ['NAOTA_CLAUDE_CLI'] = override
            with self.assertRaises(ValueError):
                self.resolve()

    def test_real_extra_directories_precede_remembered_cache(self):
        self.hide_path_and_extra(drop_extra=False)
        self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
        self.assertEqual(self.resolve(), self.extra)
        self.assertEqual(self.memory(), {'claude': str(self.old)})
        self.assertFalse(self.remembered.exists())
        self.assertEqual(self.ordinary_branch(), self.extra)

    def test_loaded_cache_wins_over_different_disk_without_cache_mutation(self):
        self.hide_path_and_extra()
        self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
        disk_bytes = self.remember_on_disk(self.current)
        self.assertEqual(self.resolve(), self.old)
        self.assertEqual(self.ordinary_branch(), self.old)
        self.assertEqual(self.remembered.read_bytes(), disk_bytes)

    def test_cold_cache_is_read_without_loading_it_and_unresolved_has_no_sdk_fallback(self):
        self.hide_path_and_extra()
        self.remember_on_disk(self.old)
        self.assertEqual(self.resolve(), self.old)
        self.assertIsNone(self.memory())
        self.assertEqual(self.ordinary_branch(), self.old)
        self.cli._BIN_NHO['data'] = None
        self.remembered.unlink()
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.resolve()
        self.assertIsNone(self.memory())
        self.assertFalse(self.remembered.exists())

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

    def test_concrete_loaded_modules_and_unmodified_runtime_discovery_required(self):
        with self.assertRaises(ValueError):
            selection.resolve_sdk_cli(types.ModuleType('claude_cli'), self.sdk, self.state)
        old_path = str(self.old)
        with patch.object(self.cli, '_THU_MUC_BIN_THEM', (str(self.old.parent),)):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        with patch.object(self.cli, 'tim_binary', lambda name: old_path):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        # The bound engine is passed in here, so ``engine.old`` is read from the SDK object.
        with patch.object(
            self.sdk.ClaudeSDK, '_options', lambda engine: {'cli_path': str(engine.old)}
        ):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        with self.assertRaises(ValueError):
            selection.resolve_sdk_cli(self.cli, self.sdk, self.root / 'different-state')

    def test_source_runtime_disagreement_cannot_claim_actual_ordinary_priority(self):
        rewritten = source_rewriter(selection._read_stable, *REORDERED_WHICH)
        with patch.object(selection, '_read_stable', side_effect=rewritten):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()

    def test_current_binary_replacement_between_resolution_passes_is_rejected(self):
        guard = nth_call_hook(
            selection._discovery_guard,
            2,
            lambda: self.current.write_bytes(b'changed inert executable'),
        )
        with patch.object(selection, '_discovery_guard', side_effect=guard):
            with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                self.resolve()
        self.assertEqual(guard.calls, 2)

    def test_missing_discovery_source_constant_returns_a_safe_unavailable_error(self):
        rewritten = source_rewriter(selection._read_stable, *DROPPED_CONSTANT)
        with patch.object(selection, '_read_stable', side_effect=rewritten):
            with self.assertRaisesRegex(ValueError, 'trial_selection_discovery_unavailable'):
                self.resolve()

    def test_loaded_cache_and_environment_change_between_passes_is_rejected(self):
        real_guard = selection._discovery_guard
        late_changes = (
            lambda: os.environ.__setitem__('NAOTA_CLAUDE_CLI', str(self.current)),
            lambda: self.cli._BIN_NHO.__setitem__('data', {'claude': str(self.current)}),
        )
        for late_change in late_changes:
            os.environ['NAOTA_CLAUDE_CLI'] = ''
            os.environ['PATH'] = str(self.root / 'empty')
            self.extra.unlink(missing_ok=True)
            self.cli._BIN_NHO['data'] = {'claude': str(self.old)}
            guard = nth_call_hook(real_guard, 2, late_change)
            with patch.object(selection, '_discovery_guard', side_effect=guard):
                with self.assertRaisesRegex(ValueError, 'discovery_changed'):
                    self.resolve()

    def test_cold_malformed_or_dead_remembered_file_is_unavailable_without_writes(self):
        self.hide_path_and_extra()
        broken_files = (
            b'{',
            b'{"claude":"missing"}',
            b'{"claude":3}',
            b'{"claude":"one","claude":"two"}',
        )
        for broken in broken_files:
            self.remembered.write_bytes(broken)
            with self.assertRaises(ValueError):
                self.resolve()
            self.assertIsNone(self.memory())
            self.assertEqual(self.remembered.read_bytes(), broken)


if __name__ == '__main__':
    unittest.main()
