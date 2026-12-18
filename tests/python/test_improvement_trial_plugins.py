"""Plugin capability capture reads what the host already loaded, never plugin code.

Each test first warms the real plugin host on scratch plugins (that step may run
trusted test code), then captures with every loader, discovery and settings entry
point patched to explode, so the projection can only use prewarmed metadata.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ast
import contextlib
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='trial-plugins-'))
# These must point into scratch before the host modules are imported.
SCRATCH_ENV_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'BRAIN_PATH': 'brain',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'SOURCES_PATH': 'sources',
}
for variable, folder in SCRATCH_ENV_FOLDERS.items():
    os.environ[variable] = str(SCRATCH / folder)

import plugins_host as H
import packs
import turn_context
from evidence_store import redact

if importlib.util.find_spec('improvement_trial_plugins'):
    import improvement_trial_plugins as P
else:
    P = None

DESCRIBE_FIELDS = (
    'slug',
    'name',
    'source',
    'description',
    'enabled',
    'loaded',
    'gated',
    'min_mode',
    'tools',
    'hooks',
    'error',
)

# Session fields that follow 'id' and 'brain' in the observed web session row.
OBSERVED_SESSION_FIELDS = {
    'channel': 'web',
    'engine': 'cli',
    'model': 'sonnet',
    'project_id': None,
    'pinned_provider': None,
    'pinned_model': None,
    'archived': 0,
}

HOST_SOURCE_FILES = (
    'plugins_host.py',
    'packs.py',
    'localefmt.py',
    'lang_registry.py',
    'turn_context.py',
)

VISIBILITY_CALLBACK_CODE = textwrap.dedent(
    """\
    def visible(root):
        raise AssertionError('must not run')
    def ping(a,c):
        return 'ok'
    def register(ctx):
        ctx.register_tool('demo_ping','desc',ping,visible_fn=visible)
    """
)

LOOKALIKE_GOAL_CODE = textwrap.dedent(
    """\
    def _visible(root):
        return True
    def ping(a,c):
        return 'ok'
    def register(ctx):
        ctx.register_tool('naota_goal','desc',ping,visible_fn=_visible)
    """
)

HELPER_IMPORTING_CODE = textwrap.dedent(
    """\
    from . import helper
    def ping(a,c):
        return helper.value()
    def register(ctx):
        ctx.register_tool('demo_ping','desc',ping)
    """
)

CLOSURE_CODE = textwrap.dedent(
    """\
    def register(ctx):
        private = 'hidden'
        def ping(a,c):
            return private
        ctx.register_tool('demo_ping','desc',ping)
    """
)


def simple_plugin_code(tools):
    """A plugin whose tools all answer 'pong'."""
    lines = ['def ping(args, ctx):', "    return 'pong'", 'def register(ctx):']
    lines += [f"    ctx.register_tool({name!r}, 'description', ping)" for name in tools]
    if not tools:
        lines.append('    pass')
    return '\n'.join(lines) + '\n'


def tree_listing(root):
    return sorted(str(path) for path in root.rglob('*'))


def touch_back(path, stat):
    """Restore the old timestamps so only the content gives an edit away."""
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@contextlib.contextmanager
def bound_turn(turn):
    token = turn_context.bind(turn)
    try:
        yield
    finally:
        turn_context.reset(token)


class PluginProjectionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(P, 'Read-only plugin projection is missing')
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.brain = self.root / 'brain'
        self.bundled = self.root / 'bundled'
        self.state = self.root / 'state'
        for folder in (self.brain, self.bundled, self.state):
            folder.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        redirected = (
            (H, 'BUNDLED_DIR', self.bundled),
            (H, 'GLOBAL_DIR', self.state / 'plugins'),
            (H, '_STATE_PATH', self.state / 'plugins.json'),
            (packs, 'PACKS_DIR', self.state / 'packs'),
            (packs, 'LEDGER', self.state / 'packs.json'),
        )
        for module, attribute, location in redirected:
            self.stack.enter_context(patch.object(module, attribute, location))
        plugin_switches = {
            'NAOTA_ENABLE_USER_PLUGINS': '',
            'NAOTA_ENABLE_VAULT_PLUGINS': '',
            'NAOTA_DISABLE_PACKS': '',
        }
        self.stack.enter_context(patch.dict(os.environ, plugin_switches))
        # Fresh host caches per test, so nothing leaks from an earlier warm-up.
        self.stack.enter_context(patch.object(H, '_cache', {}))
        self.stack.enter_context(patch.object(H, '_MANIFEST_CACHE', {}))
        self.stack.enter_context(patch.object(H, '_STATE_CACHE', {'sig': None, 'data': None}))
        self.stack.enter_context(
            patch.object(packs, '_cache', {'sig': None, 'packs': [], 'connectors': {}})
        )
        owner_turn = turn_context.make('dashboard', la_chu=True, session_id='session-1')
        self.addCleanup(turn_context.reset, turn_context.bind(owner_turn))
        self.addCleanup(H.localefmt.bo_ngon_ngu_yeu_cau, H.localefmt.dat_ngon_ngu_yeu_cau(''))

    def plugin(
        self,
        slug='alpha',
        *,
        source='bundled',
        enabled=True,
        tools=('demo_ping',),
        code=None,
        extra='',
    ):
        roots = {
            'bundled': self.bundled,
            'user': self.state / 'plugins',
            'vault': self.brain / 'plugins',
            'legacy': self.brain / 'Naota' / 'plugins',
        }
        folder = roots[source] / slug
        folder.mkdir(parents=True, exist_ok=True)
        manifest = {
            'name': 'Alpha',
            'description': 'base description',
            'enabled': enabled,
            'tools': list(tools),
            'hooks': [],
            'min_mode': 'safe',
        }
        (folder / 'plugin.yaml').write_text(json.dumps(manifest) + extra, encoding='utf-8')
        if code is None:
            code = simple_plugin_code(tools)
        (folder / 'plugin.py').write_text(code, encoding='utf-8')
        return folder

    def warm(self):
        # Warming may run the scratch plugin code on purpose; capture() never may.
        H.plugin_tools('full', str(self.brain))

    def capture(self, settings_ui=None):
        forbidden = (
            (H, '_load_all', 'loader called'),
            (H, 'plugin_tools', 'tools called'),
            (H, 'describe', 'describe called'),
            (H, '_iter_plugin_dirs', 'discovery called'),
            (H.localefmt.cfgmod, 'read_settings', 'settings read'),
        )
        with contextlib.ExitStack() as guards:
            for module, attribute, message in forbidden:
                guards.enter_context(
                    patch.object(module, attribute, side_effect=AssertionError(message))
                )
            projection = P.PluginCapabilityProjection(host=H, packs_host=packs, redactor=redact)
            return projection.capture(
                self.brain,
                observed_session={
                    'id': 'session-1',
                    'brain': str(self.brain),
                    **OBSERVED_SESSION_FIELDS,
                },
                settings_ui={'ui_lang': 'vi'} if settings_ui is None else settings_ui,
            )

    def production_plugin_rows(self):
        """What the live host shows: describe() rows trimmed to tools that are exposed."""
        exposed = {item['fn'] for item in H.plugin_tools('full', str(self.brain))[0]}
        rows = []
        for row in H.describe(str(self.brain)):
            tools = row['tools']
            if row['loaded'] and tools:
                tools = [name for name in tools if name in exposed]
                if not tools:
                    continue
            rows.append({key: tools if key == 'tools' else row[key] for key in DESCRIBE_FIELDS})
        return rows, exposed

    def loaded_plugin(self):
        return H._cache[str(self.brain) + '|True']

    # Agreement with what production shows -------------------------------------

    def test_real_prewarmed_metadata_matches_production_without_load_or_callbacks(self):
        self.plugin()
        self.plugin('off', enabled=False)
        self.warm()
        expected, exposed = self.production_plugin_rows()
        captured = self.capture()
        self.assertEqual(captured['plugins'], expected)
        self.assertEqual(captured['visible_tools'], sorted(exposed))
        self.assertNotIn('pong', json.dumps(captured))
        self.assertNotIn('complete', captured)

    def test_all_default_bundled_capabilities_match_production(self):
        self.stack.enter_context(patch.object(H, 'BUNDLED_DIR', ROOT / 'system' / 'plugins'))
        self.warm()
        expected, _ = self.production_plugin_rows()
        self.assertEqual(self.capture()['plugins'], expected)

    def test_real_bundled_goal_owner_profile_matches_actual_main_capability_branch(self):
        shipped = ROOT / 'system' / 'plugins'
        self.stack.enter_context(patch.object(H, 'BUNDLED_DIR', shipped))
        disabled = [
            folder.name
            for folder in shipped.iterdir()
            if folder.is_dir() and folder.name not in ('datetime-vn', 'naota-goal')
        ]
        H._STATE_PATH.write_text(json.dumps({'disabled': disabled}), encoding='utf-8')
        # Enabling a second agent makes the predicate for turns OUTSIDE an owner
        # chat true. An ordinary owner turn must still hide Goal without asking it.
        import resonance_store as RS

        self.stack.enter_context(patch.object(RS, 'STATE_DIR', self.state))
        self.stack.enter_context(patch.object(H.localefmt.cfgmod, 'STATE_DIR', self.state))
        goals = RS.GoalStore(self.state / 'resonance.sqlite3')
        agent = goals.agent_set_enabled(
            RS.Principal('owner', 'owner-1', str(self.brain)), 'another-agent', True
        )
        self.assertTrue(agent['enabled'])
        self.warm()
        goal_module = sys.modules['naota_plugin_bundled_naota_goal']
        with bound_turn(None):
            self.assertTrue(goal_module._visible(str(self.brain)))
        # Run the real _gather_capabilities from main.py in isolation, with stub folders.
        main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
        gather = next(
            node
            for node in main_tree.body
            if isinstance(node, ast.FunctionDef) and node.name == '_gather_capabilities'
        )
        namespace = {
            'Path': Path,
            '_brain_root': lambda _: str(self.brain),
            'plugins_host': H,
            '_agents_dir': lambda _: self.brain / 'missing-agents',
            '_workflows_dir': lambda _: self.brain / 'missing-workflows',
        }
        exec(
            compile(ast.Module(body=[gather], type_ignores=[]), str(SERVER / 'main.py'), 'exec'),
            namespace,
        )
        expected = namespace['_gather_capabilities']('unused', skills=[])['plugins']
        state_before = tree_listing(self.state)
        with patch.object(
            RS, 'GoalStore', side_effect=AssertionError('capture constructed GoalStore')
        ):
            captured = self.capture()
        self.assertEqual(captured['plugins'], expected)
        self.assertNotIn('naota_goal', captured['visible_tools'])
        self.assertNotIn('naota-goal', [row['slug'] for row in captured['plugins']])
        self.assertEqual(state_before, tree_listing(self.state))

    def test_state_env_enable_and_removal_keep_production_describe_labels(self):
        self.plugin('alpha', enabled=False)
        self.plugin('beta', source='user', tools=('user_tool',))
        self.plugin('removed', tools=('removed_tool',))
        H._STATE_PATH.write_text('{"enabled":["alpha"],"removed":["removed"]}', encoding='utf-8')
        os.environ['NAOTA_ENABLE_VAULT_PLUGINS'] = 'off'
        self.warm()
        by_slug = {row['slug']: row for row in self.capture()['plugins']}
        self.assertTrue(by_slug['alpha']['loaded'])
        self.assertTrue(by_slug['beta']['enabled'])
        self.assertFalse(by_slug['beta']['loaded'])
        self.assertTrue(by_slug['beta']['gated'])
        self.assertFalse(by_slug['removed']['enabled'])
        os.environ['NAOTA_ENABLE_USER_PLUGINS'] = 'true'
        with self.assertRaisesRegex(ValueError, 'runtime_stale'):
            self.capture()
        self.warm()
        self.assertIn('user_tool', self.capture()['visible_tools'])

    def test_duplicate_reserved_tools_use_first_visible_runtime_plugin(self):
        self.plugin('alpha', tools=('demo_ping', 'naota_read_file'))
        self.plugin('beta', tools=('demo_ping', 'other_tool'))
        self.warm()
        self.assertEqual(self.capture()['visible_tools'], ['demo_ping', 'other_tool'])

    def test_vault_shadow_order_and_layout_drift_are_observed(self):
        self.plugin('alpha')
        self.plugin('beta', source='user', tools=('user_tool',))
        self.plugin('alpha', source='legacy', tools=('legacy_tool',))
        self.warm()
        captured = self.capture()
        self.assertEqual(
            [(row['slug'], row['source']) for row in captured['plugins']],
            [('alpha', 'vault'), ('beta', 'user')],
        )
        self.assertEqual(captured['layout'], 'Naota/plugins')
        (self.brain / 'plugins').mkdir()
        with self.assertRaisesRegex(ValueError, 'runtime_stale'):
            self.capture()

    def test_empty_absence_observed_without_creating_anything(self):
        self.warm()
        files_before = tree_listing(self.root)
        captured = self.capture()
        self.assertEqual(captured['plugins'], [])
        self.assertTrue(any(not row['present'] for row in captured['directories']))
        self.assertEqual(files_before, tree_listing(self.root))

    # Cache freshness and code drift -------------------------------------------

    def test_unwarmed_or_stale_cache_is_unsupported_without_loading(self):
        self.plugin()
        with self.assertRaisesRegex(ValueError, 'runtime_unavailable'):
            self.capture()
        self.warm()
        (self.state / 'plugins.json').write_text('{"disabled":["alpha"]}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'runtime_stale'):
            self.capture()

    def test_source_same_stat_edit_disagrees_with_loaded_code(self):
        folder = self.plugin()
        self.warm()
        source = folder / 'plugin.py'
        stat = source.stat()
        source.write_text(source.read_text().replace('pong', 'evil'), encoding='utf-8')
        touch_back(source, stat)
        with self.assertRaisesRegex(ValueError, 'runtime_code_mismatch'):
            self.capture()

    def test_loaded_helper_edit_with_unchanged_host_signature_is_rejected(self):
        folder = self.plugin(code=HELPER_IMPORTING_CODE)
        helper = folder / 'helper.py'
        helper.write_text("def value():\n    return 'old'\n", encoding='utf-8')
        self.warm()
        stat = helper.stat()
        helper.write_text("def value():\n    return 'new'\n", encoding='utf-8')
        touch_back(helper, stat)
        with self.assertRaisesRegex(ValueError, 'runtime_code_mismatch'):
            self.capture()

    def test_coherent_static_runtime_metadata_change_changes_projection(self):
        self.plugin()
        self.warm()
        first = self.capture()
        loaded = self.loaded_plugin()['plugins'][0]
        loaded.tools[0]['description'] = 'New actual runtime description'
        self.assertNotEqual(first['runtime'], self.capture()['runtime'])
        loaded.ctx.vault_root = str(self.root / 'foreign')
        with self.assertRaisesRegex(ValueError, 'runtime_source_mismatch'):
            self.capture()

    def test_membership_change_during_observation_fails(self):
        self.plugin()
        self.warm()
        observe_directory = P._Observation.directory
        calls = [0]

        def add_plugin_after_first_listing(observation, root, relative):
            listing = observe_directory(observation, root, relative)
            calls[0] += 1
            if calls[0] == 1:
                self.plugin('new', enabled=False)
            return listing

        with patch.object(P._Observation, 'directory', add_plugin_after_first_listing):
            with self.assertRaisesRegex(ValueError, 'stale|changed'):
                self.capture()

    # Plugin code the projection refuses to reason about -----------------------

    def test_custom_visibility_never_executes_or_silently_hides(self):
        self.plugin(code=VISIBILITY_CALLBACK_CODE)
        H._load_all(str(self.brain))
        with self.assertRaisesRegex(ValueError, 'unsupported_plugin_visibility'):
            self.capture()

    def test_edited_goal_callback_not_accepted_as_known_predicate(self):
        # The stand-in agrees in source and at runtime; matching only the name or
        # the path must not be enough to treat it as the trusted Goal predicate.
        folder = self.plugin('naota-goal', tools=('naota_goal',), code=LOOKALIKE_GOAL_CODE)
        H._load_all(str(self.brain))
        with patch.object(P, '_GOAL_FILE', folder / 'plugin.py'):
            with self.assertRaisesRegex(ValueError, 'unsupported_plugin_visibility'):
                self.capture()

    def test_unknown_loader_error_and_closure_are_not_silent_fallbacks(self):
        self.plugin(code=CLOSURE_CODE)
        self.warm()
        with self.assertRaisesRegex(ValueError, 'unsupported_plugin_closure'):
            self.capture()
        self.loaded_plugin()['errors']['alpha'] = 'Private runtime details'
        with self.assertRaisesRegex(ValueError, 'runtime_errors'):
            self.capture()

    def test_pack_inventory_rejected_explicitly_including_disabled_pack(self):
        (packs.PACKS_DIR / 'demo' / 'plugins').mkdir(parents=True)
        packs.LEDGER.write_text('{"demo":{"enabled":false}}', encoding='utf-8')
        self.warm()
        with self.assertRaisesRegex(ValueError, 'unsupported_pack_context'):
            self.capture()

    # Source files: hashes, secrets, links, limits -----------------------------

    def test_typed_source_hashes_include_helpers_without_source_text(self):
        folder = self.plugin()
        helper = folder / 'unused.py'
        helper.write_bytes(b'# public helper description\r\n')
        self.warm()
        captured = self.capture()
        helper_row = next(
            row for row in captured['sources'] if row['relative'].endswith('unused.py')
        )
        self.assertEqual(helper_row['hash'], hashlib.sha256(helper.read_bytes()).hexdigest())
        self.assertNotIn('public helper description', json.dumps(captured))
        helper.unlink()
        self.assertNotEqual(captured, self.capture())

    def test_host_semantic_sources_are_typed_dependencies(self):
        self.warm()
        captured = self.capture()
        present = {
            Path(row['root']) / row['relative'] for row in captured['sources'] if row['present']
        }
        self.assertTrue({SERVER / name for name in HOST_SOURCE_FILES} <= present)

    def test_credentials_and_malformed_source_fail_closed(self):
        folder = self.plugin()
        self.warm()
        (folder / 'helper.py').write_text("KEY='sk-" + 'A' * 36 + "'", encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'credential_bearing'):
            self.capture()
        (folder / 'helper.py').unlink()
        (folder / 'plugin.yaml').write_text('enabled: true\nenabled: false\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'invalid_plugin_metadata'):
            self.capture()

    def test_yaml_alias_metadata_rejected_without_expanding(self):
        folder = self.plugin()
        self.warm()
        (folder / 'plugin.yaml').write_text(
            'name: &n Alpha\ndescription: *n\nenabled: true\n', encoding='utf-8'
        )
        with self.assertRaisesRegex(ValueError, 'invalid_plugin_metadata'):
            self.capture()

    def test_symlink_source_rejected(self):
        folder = self.plugin()
        self.warm()
        try:
            (folder / 'helper.py').symlink_to(folder / 'plugin.py')
        except OSError:
            self.skipTest('symlink unavailable')
        with self.assertRaises((ValueError, PermissionError)):
            self.capture()

    def test_hardlinked_code_is_rejected_without_reading_alias(self):
        folder = self.plugin()
        self.warm()
        os.link(folder / 'plugin.py', folder / 'helper.py')
        with self.assertRaisesRegex(ValueError, 'linked_plugin_source'):
            self.capture()

    def test_source_limits_and_unsafe_host_dependencies_fail_closed(self):
        self.plugin()
        self.warm()
        with patch.object(P, 'MAX_PLUGIN_FILES', 1):
            with self.assertRaisesRegex(ValueError, 'sources_too_large'):
                self.capture()
        with self.assertRaises(TypeError):
            P.PluginCapabilityProjection(host=object(), packs_host=packs, redactor=redact)

        async def coroutine_redactor(value):
            return value

        with self.assertRaises(TypeError):
            P.PluginCapabilityProjection(host=H, packs_host=packs, redactor=coroutine_redactor)

    # Which turn, locale and UI fields are allowed -----------------------------

    def test_locale_uses_actual_request_then_nonsecret_settings(self):
        folder = self.plugin()
        manifest = json.loads((folder / 'plugin.yaml').read_text())
        manifest.update(name_en='English', description_en='English description')
        (folder / 'plugin.yaml').write_text(json.dumps(manifest), encoding='utf-8')
        self.warm()
        self.assertEqual(self.capture({'ui_lang': 'en-US'})['plugins'][0]['name'], 'English')
        # An explicit request language beats the saved UI setting.
        token = H.localefmt.dat_ngon_ngu_yeu_cau('vi')
        try:
            captured = self.capture({'ui_lang': 'en'})
            self.assertEqual(captured['plugins'][0]['name'], 'Alpha')
            self.assertEqual(captured['plugins'][0]['description'], 'base description')
        finally:
            H.localefmt.bo_ngon_ngu_yeu_cau(token)

    def test_agent_missing_or_nonowner_turn_rejected(self):
        self.warm()
        unsupported_turns = (
            turn_context.make('dashboard', la_chu=False),
            turn_context.make('telegram', la_chu=True),
            turn_context.make('dashboard', la_chu=True, agent={'key': 'agent-1'}),
        )
        for turn in unsupported_turns:
            with bound_turn(turn):
                with self.assertRaisesRegex(ValueError, 'unsupported_plugin_surface'):
                    self.capture()

    def test_absent_ambient_turn_uses_observed_web_session_profile(self):
        self.plugin()
        self.warm()
        with bound_turn(None):
            self.assertEqual(self.capture()['visible_tools'], ['demo_ping'])

    def test_opaque_or_crossbrain_surface_and_extra_ui_fields_rejected(self):
        self.warm()
        projection = P.PluginCapabilityProjection(host=H, packs_host=packs, redactor=redact)
        with self.assertRaisesRegex(ValueError, 'unsupported_plugin_surface'):
            projection.capture(
                self.brain,
                observed_session={'channel': 'web', 'brain': str(self.brain)},
                settings_ui={'ui_lang': 'vi'},
            )
        with self.assertRaisesRegex(ValueError, 'invalid_plugin_ui_projection'):
            self.capture({'ui_lang': 'vi', 'api_key': 'private'})


if __name__ == '__main__':
    unittest.main()
