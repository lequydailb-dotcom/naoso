"""Plugin projection for trials reads what the host already loaded and never runs plugins.

Each test lays out scratch plugins, warms the host once on purpose (that step may load
the scratch code), then captures the projection while every loader, describe and
settings entry point is patched to fail loudly if touched.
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
import unittest
from pathlib import Path
from unittest.mock import patch

# The host modules read these paths at import time, so point them at scratch first.
SCRATCH = Path(tempfile.mkdtemp(prefix='trial-plugins-'))
_SCRATCH_ENV = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('BRAIN_PATH', 'brain'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
)
for _variable, _folder in _SCRATCH_ENV:
    os.environ[_variable] = str(SCRATCH / _folder)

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
WEB_SESSION = {
    'id': 'session-1',
    'channel': 'web',
    'engine': 'cli',
    'model': 'sonnet',
    'project_id': None,
    'pinned_provider': None,
    'pinned_model': None,
    'archived': 0,
}
HOST_DEPENDENCIES = (
    'plugins_host.py',
    'packs.py',
    'localefmt.py',
    'lang_registry.py',
    'turn_context.py',
)


def _code(*lines):
    return '\n'.join(lines) + '\n'


# A visibility callback that would blow up if the projection ever called it.
EXPLODING_VISIBILITY = _code(
    'def visible(root):',
    "    raise AssertionError('must not run')",
    'def ping(a,c):',
    "    return 'ok'",
    'def register(ctx):',
    "    ctx.register_tool('demo_ping','desc',ping,visible_fn=visible)",
)
# Looks like the bundled Goal plugin by name and path, but is not its real code.
FAKE_GOAL = _code(
    'def _visible(root):',
    '    return True',
    'def ping(a,c):',
    "    return 'ok'",
    'def register(ctx):',
    "    ctx.register_tool('naota_goal','desc',ping,visible_fn=_visible)",
)
USES_HELPER = _code(
    'from . import helper',
    'def ping(a,c):',
    '    return helper.value()',
    'def register(ctx):',
    "    ctx.register_tool('demo_ping','desc',ping)",
)
CLOSURE_TOOL = _code(
    'def register(ctx):',
    "    private = 'hidden'",
    '    def ping(a,c):',
    '        return private',
    "    ctx.register_tool('demo_ping','desc',ping)",
)


def _ping_plugin_code(tool_names):
    """Plugin source that registers every name in `tool_names` on one ping callback."""
    body = "def ping(args, ctx):\n    return 'pong'\ndef register(ctx):\n"
    for name in tool_names:
        body += f"    ctx.register_tool({name!r}, 'description', ping)\n"
    if not tool_names:
        body += '    pass\n'
    return body


def _tree_listing(folder):
    return sorted(str(path) for path in folder.rglob('*'))


def _rewrite_keeping_stat(path, text):
    """Change a file's content while restoring its old timestamps."""
    before = path.stat()
    path.write_text(text, encoding='utf-8')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


class PluginProjectionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(P, 'Read-only plugin projection is missing')
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.brain = self.root / 'brain'
        self.bundled = self.root / 'bundled'
        self.state = self.root / 'state'
        self.brain.mkdir()
        self.bundled.mkdir()
        self.state.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self._isolate_host()
        turn_token = turn_context.bind(
            turn_context.make('dashboard', la_chu=True, session_id='session-1')
        )
        self.addCleanup(turn_context.reset, turn_token)
        language_token = H.localefmt.dat_ngon_ngu_yeu_cau('')
        self.addCleanup(H.localefmt.bo_ngon_ngu_yeu_cau, language_token)

    def _isolate_host(self):
        """Point the plugin and pack hosts at scratch folders with empty caches."""
        redirects = [
            (H, 'BUNDLED_DIR', self.bundled),
            (H, 'GLOBAL_DIR', self.state / 'plugins'),
            (H, '_STATE_PATH', self.state / 'plugins.json'),
            (packs, 'PACKS_DIR', self.state / 'packs'),
            (packs, 'LEDGER', self.state / 'packs.json'),
            (H, '_cache', {}),
            (H, '_MANIFEST_CACHE', {}),
            (H, '_STATE_CACHE', {'sig': None, 'data': None}),
            (packs, '_cache', {'sig': None, 'packs': [], 'connectors': {}}),
        ]
        for module, attribute, value in redirects:
            self.stack.enter_context(patch.object(module, attribute, value))
        cleared_flags = dict.fromkeys(
            ('NAOTA_ENABLE_USER_PLUGINS', 'NAOTA_ENABLE_VAULT_PLUGINS', 'NAOTA_DISABLE_PACKS'), ''
        )
        self.stack.enter_context(patch.dict(os.environ, cleared_flags))

    def _plugin_home(self, source):
        homes = {
            'bundled': self.bundled,
            'user': self.state / 'plugins',
            'vault': self.brain / 'plugins',
            'legacy': self.brain / 'Naota' / 'plugins',
        }
        return homes[source]

    def _add_plugin(
        self, slug='alpha', *, source='bundled', enabled=True, tools=('demo_ping',), code=None
    ):
        folder = self._plugin_home(source) / slug
        folder.mkdir(parents=True, exist_ok=True)
        manifest = {
            'name': 'Alpha',
            'description': 'base description',
            'enabled': enabled,
            'tools': list(tools),
            'hooks': [],
            'min_mode': 'safe',
        }
        (folder / 'plugin.yaml').write_text(json.dumps(manifest), encoding='utf-8')
        source_code = _ping_plugin_code(tools) if code is None else code
        (folder / 'plugin.py').write_text(source_code, encoding='utf-8')
        return folder

    def _warm(self):
        # Warming is test setup and may run trusted scratch code; capture must not.
        H.plugin_tools('full', str(self.brain))

    def _projection(self):
        return P.PluginCapabilityProjection(host=H, packs_host=packs, redactor=redact)

    def _capture(self, settings_ui=None):
        tripwires = (
            (H, '_load_all', 'loader called'),
            (H, 'plugin_tools', 'tools called'),
            (H, 'describe', 'describe called'),
            (H, '_iter_plugin_dirs', 'discovery called'),
            (H.localefmt.cfgmod, 'read_settings', 'settings read'),
        )
        session = {**WEB_SESSION, 'brain': str(self.brain)}
        ui = {'ui_lang': 'vi'} if settings_ui is None else settings_ui
        with contextlib.ExitStack() as guards:
            for module, attribute, message in tripwires:
                guards.enter_context(
                    patch.object(module, attribute, side_effect=AssertionError(message))
                )
            return self._projection().capture(self.brain, observed_session=session, settings_ui=ui)

    def _production_view(self):
        """What the dashboard would list: describe() rows trimmed to visible tools."""
        visible = {item['fn'] for item in H.plugin_tools('full', str(self.brain))[0]}
        rows = []
        for described in H.describe(str(self.brain)):
            tools = described['tools']
            if described['loaded'] and tools:
                tools = [name for name in tools if name in visible]
                if not tools:
                    continue
            row = {field: described[field] for field in DESCRIBE_FIELDS}
            row['tools'] = tools
            rows.append(row)
        return visible, rows

    def _live_cache(self):
        return H._cache[str(self.brain) + '|True']

    @contextlib.contextmanager
    def _turn(self, context):
        token = turn_context.bind(context)
        try:
            yield
        finally:
            turn_context.reset(token)

    def test_projection_equals_the_dashboard_view_and_hides_tool_output(self):
        self._add_plugin()
        self._add_plugin('off', enabled=False)
        self._warm()
        visible, dashboard_rows = self._production_view()
        projected = self._capture()
        self.assertEqual(projected['plugins'], dashboard_rows)
        self.assertEqual(projected['visible_tools'], sorted(visible))
        self.assertNotIn('pong', json.dumps(projected))
        self.assertNotIn('complete', projected)

    def test_no_plugins_reports_missing_folders_and_creates_none(self):
        self._warm()
        listing = _tree_listing(self.root)
        projected = self._capture()
        self.assertEqual(projected['plugins'], [])
        self.assertTrue(any(not row['present'] for row in projected['directories']))
        self.assertEqual(listing, _tree_listing(self.root))

    def test_cold_or_outdated_host_cache_is_refused_not_reloaded(self):
        self._add_plugin()
        with self.assertRaisesRegex(ValueError, 'runtime_unavailable'):
            self._capture()
        self._warm()
        (self.state / 'plugins.json').write_text('{"disabled":["alpha"]}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'runtime_stale'):
            self._capture()

    def test_edit_that_keeps_file_stat_still_mismatches_loaded_code(self):
        plugin_file = self._add_plugin() / 'plugin.py'
        self._warm()
        _rewrite_keeping_stat(plugin_file, plugin_file.read_text().replace('pong', 'evil'))
        with self.assertRaisesRegex(ValueError, 'runtime_code_mismatch'):
            self._capture()

    def test_custom_visibility_callback_is_refused_without_running_it(self):
        self._add_plugin(code=EXPLODING_VISIBILITY)
        H._load_all(str(self.brain))
        with self.assertRaisesRegex(ValueError, 'unsupported_plugin_visibility'):
            self._capture()

    def test_legacy_vault_folder_shadows_bundled_and_new_layout_is_drift(self):
        self._add_plugin('alpha')
        self._add_plugin('beta', source='user', tools=('user_tool',))
        self._add_plugin('alpha', source='legacy', tools=('legacy_tool',))
        self._warm()
        projected = self._capture()
        self.assertEqual(
            [(row['slug'], row['source']) for row in projected['plugins']],
            [('alpha', 'vault'), ('beta', 'user')],
        )
        self.assertEqual(projected['layout'], 'Naota/plugins')
        (self.brain / 'plugins').mkdir()
        with self.assertRaisesRegex(ValueError, 'runtime_stale'):
            self._capture()

    def test_request_language_wins_over_the_settings_language(self):
        manifest_file = self._add_plugin() / 'plugin.yaml'
        manifest = json.loads(manifest_file.read_text())
        manifest.update(name_en='English', description_en='English description')
        manifest_file.write_text(json.dumps(manifest), encoding='utf-8')
        self._warm()
        self.assertEqual(self._capture({'ui_lang': 'en-US'})['plugins'][0]['name'], 'English')
        request_language = H.localefmt.dat_ngon_ngu_yeu_cau('vi')
        try:
            first_plugin = self._capture({'ui_lang': 'en'})['plugins'][0]
            self.assertEqual(first_plugin['name'], 'Alpha')
            self.assertEqual(first_plugin['description'], 'base description')
        finally:
            H.localefmt.bo_ngon_ngu_yeu_cau(request_language)

    def test_any_installed_pack_is_refused_even_when_disabled(self):
        (packs.PACKS_DIR / 'demo' / 'plugins').mkdir(parents=True)
        packs.LEDGER.write_text('{"demo":{"enabled":false}}', encoding='utf-8')
        self._warm()
        with self.assertRaisesRegex(ValueError, 'unsupported_pack_context'):
            self._capture()

    def test_duplicate_or_reserved_tool_names_keep_the_first_visible_owner(self):
        self._add_plugin('alpha', tools=('demo_ping', 'naota_read_file'))
        self._add_plugin('beta', tools=('demo_ping', 'other_tool'))
        self._warm()
        self.assertEqual(self._capture()['visible_tools'], ['demo_ping', 'other_tool'])

    def test_non_owner_agent_or_non_dashboard_turns_are_refused(self):
        self._warm()
        foreign_turns = (
            turn_context.make('dashboard', la_chu=False),
            turn_context.make('telegram', la_chu=True),
            turn_context.make('dashboard', la_chu=True, agent={'key': 'agent-1'}),
        )
        for foreign in foreign_turns:
            with self._turn(foreign):
                with self.assertRaisesRegex(ValueError, 'unsupported_plugin_surface'):
                    self._capture()

    def test_without_an_ambient_turn_the_observed_web_session_is_used(self):
        self._add_plugin()
        self._warm()
        with self._turn(None):
            self.assertEqual(self._capture()['visible_tools'], ['demo_ping'])

    def _gather_capabilities_from_main(self):
        """Compile main._gather_capabilities alone, wired to this scratch brain."""
        main_path = SERVER / 'main.py'
        tree = ast.parse(main_path.read_text(encoding='utf-8'))
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == '_gather_capabilities'
        )
        namespace = {
            'Path': Path,
            '_brain_root': lambda _: str(self.brain),
            'plugins_host': H,
            '_agents_dir': lambda _: self.brain / 'missing-agents',
            '_workflows_dir': lambda _: self.brain / 'missing-workflows',
        }
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, str(main_path), 'exec'), namespace)
        return namespace['_gather_capabilities']

    def test_bundled_goal_is_hidden_on_an_owner_turn_like_main_capabilities(self):
        bundled_plugins = ROOT / 'system' / 'plugins'
        self.stack.enter_context(patch.object(H, 'BUNDLED_DIR', bundled_plugins))
        kept = ('datetime-vn', 'naota-goal')
        disabled = [
            folder.name
            for folder in bundled_plugins.iterdir()
            if folder.is_dir() and folder.name not in kept
        ]
        H._STATE_PATH.write_text(json.dumps({'disabled': disabled}), encoding='utf-8')
        # An enabled agent makes Goal visible outside a turn. The owner turn being
        # projected must still hide Goal, and must not even look at that agent.
        import resonance_store as RS

        self.stack.enter_context(patch.object(RS, 'STATE_DIR', self.state))
        self.stack.enter_context(patch.object(H.localefmt.cfgmod, 'STATE_DIR', self.state))
        goal_store = RS.GoalStore(self.state / 'resonance.sqlite3')
        owner = RS.Principal('owner', 'owner-1', str(self.brain))
        agent = goal_store.agent_set_enabled(owner, 'another-agent', True)
        self.assertTrue(agent['enabled'])
        self._warm()
        goal_module = sys.modules['naota_plugin_bundled_naota_goal']
        with self._turn(None):
            self.assertTrue(goal_module._visible(str(self.brain)))
        main_rows = self._gather_capabilities_from_main()('unused', skills=[])['plugins']
        state_listing = _tree_listing(self.state)
        store_tripwire = AssertionError('capture constructed GoalStore')
        with patch.object(RS, 'GoalStore', side_effect=store_tripwire):
            projected = self._capture()
        self.assertEqual(projected['plugins'], main_rows)
        self.assertNotIn('naota_goal', projected['visible_tools'])
        self.assertNotIn('naota-goal', [row['slug'] for row in projected['plugins']])
        self.assertEqual(state_listing, _tree_listing(self.state))

    def test_lookalike_goal_callback_is_not_trusted_as_the_known_one(self):
        # Name and path match the real Goal file; source and runtime agree. Still refused.
        folder = self._add_plugin('naota-goal', tools=('naota_goal',), code=FAKE_GOAL)
        H._load_all(str(self.brain))
        with patch.object(P, '_GOAL_FILE', folder / 'plugin.py'):
            with self.assertRaisesRegex(ValueError, 'unsupported_plugin_visibility'):
                self._capture()

    def test_helper_module_edited_behind_the_loaded_code_is_caught(self):
        folder = self._add_plugin(code=USES_HELPER)
        helper = folder / 'helper.py'
        helper.write_text("def value():\n    return 'old'\n", encoding='utf-8')
        self._warm()
        _rewrite_keeping_stat(helper, "def value():\n    return 'new'\n")
        with self.assertRaisesRegex(ValueError, 'runtime_code_mismatch'):
            self._capture()

    def test_every_source_file_is_hashed_but_its_text_never_appears(self):
        helper = self._add_plugin() / 'unused.py'
        helper.write_bytes(b'# public helper description\r\n')
        self._warm()
        projected = self._capture()
        record = next(row for row in projected['sources'] if row['relative'].endswith('unused.py'))
        self.assertEqual(record['hash'], hashlib.sha256(helper.read_bytes()).hexdigest())
        self.assertNotIn('public helper description', json.dumps(projected))
        helper.unlink()
        self.assertNotEqual(projected, self._capture())

    def test_secret_in_source_or_duplicate_manifest_key_fails_closed(self):
        folder = self._add_plugin()
        self._warm()
        leaked_key = "KEY='sk-" + 'A' * 36 + "'"
        (folder / 'helper.py').write_text(leaked_key, encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'credential_bearing'):
            self._capture()
        (folder / 'helper.py').unlink()
        (folder / 'plugin.yaml').write_text('enabled: true\nenabled: false\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'invalid_plugin_metadata'):
            self._capture()

    def test_symlinked_source_file_is_refused(self):
        folder = self._add_plugin()
        self._warm()
        try:
            (folder / 'helper.py').symlink_to(folder / 'plugin.py')
        except OSError:
            self.skipTest('symlink unavailable')
        with self.assertRaises((ValueError, PermissionError)):
            self._capture()

    def test_plugin_appearing_mid_scan_fails_the_capture(self):
        self._add_plugin()
        self._warm()
        real_directory = P._Observation.directory
        scanned = []

        def add_plugin_after_first_scan(observation, root, relative):
            listing = real_directory(observation, root, relative)
            scanned.append(relative)
            if len(scanned) == 1:
                self._add_plugin('new', enabled=False)
            return listing

        with patch.object(P._Observation, 'directory', add_plugin_after_first_scan):
            with self.assertRaisesRegex(ValueError, 'stale|changed'):
                self._capture()

    def test_shipped_bundled_plugins_project_exactly_like_the_dashboard(self):
        self.stack.enter_context(patch.object(H, 'BUNDLED_DIR', ROOT / 'system' / 'plugins'))
        self._warm()
        _, dashboard_rows = self._production_view()
        self.assertEqual(self._capture()['plugins'], dashboard_rows)

    def test_state_file_and_env_switches_keep_describe_labels(self):
        self._add_plugin('alpha', enabled=False)
        self._add_plugin('beta', source='user', tools=('user_tool',))
        self._add_plugin('removed', tools=('removed_tool',))
        H._STATE_PATH.write_text('{"enabled":["alpha"],"removed":["removed"]}', encoding='utf-8')
        os.environ['NAOTA_ENABLE_VAULT_PLUGINS'] = 'off'
        self._warm()
        by_slug = {row['slug']: row for row in self._capture()['plugins']}
        self.assertTrue(by_slug['alpha']['loaded'])
        self.assertTrue(by_slug['beta']['enabled'])
        self.assertFalse(by_slug['beta']['loaded'])
        self.assertTrue(by_slug['beta']['gated'])
        self.assertFalse(by_slug['removed']['enabled'])
        os.environ['NAOTA_ENABLE_USER_PLUGINS'] = 'true'
        with self.assertRaisesRegex(ValueError, 'runtime_stale'):
            self._capture()
        self._warm()
        self.assertIn('user_tool', self._capture()['visible_tools'])

    def test_runtime_metadata_change_moves_the_hash_and_foreign_root_is_refused(self):
        self._add_plugin()
        self._warm()
        before = self._capture()
        loaded_plugin = self._live_cache()['plugins'][0]
        loaded_plugin.tools[0]['description'] = 'New actual runtime description'
        self.assertNotEqual(before['runtime'], self._capture()['runtime'])
        loaded_plugin.ctx.vault_root = str(self.root / 'foreign')
        with self.assertRaisesRegex(ValueError, 'runtime_source_mismatch'):
            self._capture()

    def test_closures_and_unknown_loader_errors_are_refused_not_skipped(self):
        self._add_plugin(code=CLOSURE_TOOL)
        self._warm()
        with self.assertRaisesRegex(ValueError, 'unsupported_plugin_closure'):
            self._capture()
        self._live_cache()['errors']['alpha'] = 'Private runtime details'
        with self.assertRaisesRegex(ValueError, 'runtime_errors'):
            self._capture()

    def test_file_limit_and_wrongly_typed_dependencies_fail_closed(self):
        self._add_plugin()
        self._warm()
        with patch.object(P, 'MAX_PLUGIN_FILES', 1):
            with self.assertRaisesRegex(ValueError, 'sources_too_large'):
                self._capture()
        with self.assertRaises(TypeError):
            P.PluginCapabilityProjection(host=object(), packs_host=packs, redactor=redact)

        async def coroutine_redactor(value):
            return value

        with self.assertRaises(TypeError):
            P.PluginCapabilityProjection(host=H, packs_host=packs, redactor=coroutine_redactor)

    def test_partial_session_or_extra_ui_settings_are_refused(self):
        self._warm()
        with self.assertRaisesRegex(ValueError, 'unsupported_plugin_surface'):
            self._projection().capture(
                self.brain,
                observed_session={'channel': 'web', 'brain': str(self.brain)},
                settings_ui={'ui_lang': 'vi'},
            )
        with self.assertRaisesRegex(ValueError, 'invalid_plugin_ui_projection'):
            self._capture({'ui_lang': 'vi', 'api_key': 'private'})

    def test_hard_linked_source_is_refused_before_reading_the_alias(self):
        folder = self._add_plugin()
        self._warm()
        os.link(folder / 'plugin.py', folder / 'helper.py')
        with self.assertRaisesRegex(ValueError, 'linked_plugin_source'):
            self._capture()

    def test_host_modules_are_listed_as_typed_source_dependencies(self):
        self._warm()
        projected = self._capture()
        present = {
            Path(row['root']) / row['relative'] for row in projected['sources'] if row['present']
        }
        self.assertTrue({SERVER / name for name in HOST_DEPENDENCIES} <= present)

    def test_yaml_alias_in_manifest_is_refused_unexpanded(self):
        folder = self._add_plugin()
        self._warm()
        (folder / 'plugin.yaml').write_text(
            'name: &n Alpha\ndescription: *n\nenabled: true\n', encoding='utf-8'
        )
        with self.assertRaisesRegex(ValueError, 'invalid_plugin_metadata'):
            self._capture()


if __name__ == '__main__':
    unittest.main()
