"""Dashboard context capture for trials, built from real scratch inputs.

The capture must rebuild the same protected prompt the dashboard would send, but
without ever calling the live prompt builders. Every test runs against a throwaway
brain, state folder and session database.
"""

from _paths import ROOT, SERVER  # noqa: F401

import atexit
import contextlib
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

# A temp folder under the user's home would pick up the real ~/.claude settings of
# its ancestors. On Windows we therefore use a scratch folder at the drive root.
if os.name == 'nt':
    _SCRATCH_PARENT = Path(tempfile.gettempdir()).anchor
else:
    _SCRATCH_PARENT = tempfile.gettempdir()
_SCRATCH_LIFETIME = tempfile.TemporaryDirectory(prefix='trial-dashboard-', dir=_SCRATCH_PARENT)
SCRATCH = Path(_SCRATCH_LIFETIME.name)
_BOOT_ENV = (
    ('NAOTA_STATE_DIR', 'boot-state'),
    ('BRAINS_DIR', 'boot-brains'),
    ('BRAIN_PATH', 'boot-brain'),
    ('OBSIDIAN_VAULT_PATH', 'boot-vault'),
    ('SOURCES_PATH', 'boot-sources'),
    ('NAOTA_SESSIONS_DB', 'boot-sessions.db'),
)
for _variable, _name in _BOOT_ENV:
    os.environ[_variable] = str(SCRATCH / _name)

import main as H

# Importing main opens databases inside the scratch folder. Close them at exit so the
# folder can be deleted on Windows. If main was already imported by another test with
# its own paths, those stores are not ours and are left alone.
_BOOT_STATE = SCRATCH / 'boot-state'
_boot_stores = (
    (H.tasks_feature.store, 'kanban.sqlite3'),
    (H.watch_feature.store, 'web_watch.sqlite3'),
    (H.login_vault.current().store, 'login_vault.sqlite3'),
)
for _boot_store, _boot_file in _boot_stores:
    if _boot_store.path == _BOOT_STATE / _boot_file:
        atexit.register(_boot_store.close)
_boot_sessions = H.sessions._store
if _boot_sessions is not None and _boot_sessions.db_path == SCRATCH / 'boot-sessions.db':
    atexit.register(_boot_sessions.close)
import packs
import turn_context
from evidence_store import redact
from resonance_store import Principal
from improvement_trial_sql_context import SQLiteContextProjection, ExistingSQLiteSource
from improvement_trial_plugins import PluginCapabilityProjection

if importlib.util.find_spec('improvement_trial_dashboard'):
    import improvement_trial_dashboard as D
else:
    D = None

TARGET_REF = 'skills/custom/SKILL.md'
TARGET_TEXT = (
    '---\nname: Custom\ndescription: Perform custom work\ngroup: General\n---\n'
    'PRIVATE MUTABLE TARGET BODY\n'
)
INSERT_SESSION_FILE = (
    'INSERT INTO session_files(id,session_id,path,name,pinned,added_at) VALUES(?,?,?,?,?,?)'
)
INSERT_SESSION_LINK = (
    'INSERT INTO session_links(id,session_id,url,label,pinned,added_at) VALUES(?,?,?,?,?,?)'
)
NO_CODING_SESSIONS = '{"version":2,"thu_muc":[],"phien":{}}'
CHANGED = 'changed'
NATIVE_AMBIENT = 'native_ambient'


class _NoBirthTimeStat:
    """A stat result that behaves like POSIX: no birth time, ctime follows edits."""

    def __init__(self, real_stat):
        self.real_stat = real_stat

    def __getattr__(self, name):
        if name in {'st_birthtime', 'st_birthtime_ns'}:
            raise AttributeError(name)
        if name == 'st_ctime_ns':
            return self.real_stat.st_mtime_ns
        if name == 'st_ctime':
            return self.real_stat.st_mtime
        return getattr(self.real_stat, name)


@contextlib.contextmanager
def _posix_change_time_stats():
    """Pretend the filesystem has no birth time, so ctime is the only change signal.

    The real scratch files still provide identity, permissions and times; only the
    view is reshaped. mtime stands in for ctime so the result is the same on Windows.
    Path and descriptor stats are reshaped alike.
    """
    real_stat = Path.stat
    real_lstat = Path.lstat
    real_fstat = os.fstat

    def posix_stat(path, *args, **kwargs):
        return _NoBirthTimeStat(real_stat(path, *args, **kwargs))

    def posix_lstat(path, *args, **kwargs):
        return _NoBirthTimeStat(real_lstat(path, *args, **kwargs))

    def posix_fstat(*args, **kwargs):
        return _NoBirthTimeStat(real_fstat(*args, **kwargs))

    with (
        patch.object(Path, 'stat', posix_stat),
        patch.object(Path, 'lstat', posix_lstat),
        patch.object(os, 'fstat', posix_fstat),
    ):
        yield


def _live_builder_code_ids():
    """Code objects of the live prompt builders that a capture must never run."""
    builders = (
        H.build_system_prompt,
        H._brain_memory_dir,
        H.cfgmod.read_settings,
        H.system_sync.ensure_synced,
        H.system_sync.mirror_skills,
        H._project_block,
        H._session_block,
        H.get_store,
        H.plugins_host._load_all,
        H.usage_store.summary,
        H.coding_store._load,
        H.localefmt.ten_tz,
        H.localefmt.now,
        H.context_compiler.dong_ho,
    )
    return {id(builder.__code__) for builder in builders if hasattr(builder, '__code__')}


class DashboardTests(unittest.TestCase):
    # Other test files reuse setUp, write, brain, state, root, owner, store,
    # workflow, surface, targets and stack.
    def setUp(self):
        self.assertIsNotNone(D, 'Concrete dashboard context capture is missing')
        self.root = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.brain = self.root / 'brain'
        self.state = self.root / 'state'
        self.app = self.root / 'app'
        self.native = self.root / '.claude'
        for folder in (self.brain, self.state, self.app, self.native):
            folder.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self._redirect_host()
        self.owner = Principal('owner', 'owner-1', str(self.brain))
        self._open_stores()
        self._seed_session_rows()
        self.sql = self._sql_projection()
        self.plugins = PluginCapabilityProjection(
            host=H.plugins_host, packs_host=packs, redactor=redact
        )
        self.settings = {
            'model': {
                'main': {'provider': 'anthropic-cli', 'model': 'sonnet'},
                'reasoning': 'high',
                'fast': False,
                'claude_auth': 'subscription',
            },
            'locale': {'ui_lang': 'vi', 'reply_lang': 'auto', 'tz': 'Asia/Ho_Chi_Minh'},
            'context_runtime': {
                'mode': 'off',
                'preset_choice': {'level': 'off', 'source': 'user', 'at': ''},
            },
        }
        self.save_settings()
        self._seed_owner_files()
        self.surface = {'kind': 'dashboard', 'session_id': 'session-1', 'language': 'vi'}
        self.targets = [self._target_record()]
        (self.brain / 'agents').mkdir()
        (self.brain / 'workflows').mkdir()
        self._mark_brain_synced()
        H.plugins_host._load_all(str(self.brain))
        self.frozen_now = datetime(2026, 10, 23, 3, 15, tzinfo=timezone.utc)

    def _redirect_host(self):
        """Point every path and cache main reads at this test's scratch folders."""
        self.stack.enter_context(patch.object(Path, 'home', return_value=self.root))
        env = {
            'NAOTA_PORT': '7777',
            'NAOTA_ENABLE_USER_PLUGINS': '',
            'NAOTA_ENABLE_VAULT_PLUGINS': '',
            'NAOTA_DISABLE_PACKS': '',
            'NAOTA_FILES_ROOT': 'brain',
        }
        self.stack.enter_context(patch.dict(os.environ, env))
        os.environ.pop('CLAUDE_CONFIG_DIR', None)
        plugins_host = H.plugins_host
        redirects = [
            (H, 'CLAUDE_MD_PATH', self.app / 'CLAUDE.md'),
            (H.cfgmod, 'STATE_DIR', self.state),
            (H.cfgmod, 'SETTINGS_PATH', self.state / 'settings.json'),
            (H.coding_store, 'STORE_PATH', self.state / 'coding.json'),
            (H.usage_store, '_PATH', self.state / 'usage.json'),
            (plugins_host, 'BUNDLED_DIR', self.app / 'plugins'),
            (plugins_host, 'GLOBAL_DIR', self.state / 'plugins'),
            (plugins_host, '_STATE_PATH', self.state / 'plugins.json'),
            (packs, 'PACKS_DIR', self.state / 'packs'),
            (packs, 'LEDGER', self.state / 'packs.json'),
            (plugins_host, '_cache', {}),
            (plugins_host, '_MANIFEST_CACHE', {}),
            (plugins_host, '_STATE_CACHE', {'sig': None, 'data': None}),
            (packs, '_cache', {'sig': None, 'packs': [], 'connectors': {}}),
            (H, '_PIN_LIMITED', {}),
            (H, '_TG_BOT', None),
        ]
        for module, attribute, value in redirects:
            self.stack.enter_context(patch.object(module, attribute, value))

    def _open_stores(self):
        self.store = H.sessions.SessionStore(self.state / 'sessions.db')
        self.addCleanup(self.store.close)
        if hasattr(H, 'workflow_runs'):
            workflow_module = H.workflow_runs
        else:
            import workflow_runs as workflow_module
        self.workflow = workflow_module.WorkflowRunStore(self.state / 'workflow.db')
        self.addCleanup(self.workflow._db.close)

    def _seed_session_rows(self):
        self._sql(
            'INSERT INTO projects(id,brain,name,instructions,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?)',
            (
                'project-1',
                str(self.brain),
                'Owner Project',
                'Always retain this project rule.',
                1,
                1,
            ),
        )
        self._sql(
            'INSERT INTO sessions(id,brain,engine,model,channel,project_id,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?)',
            ('session-1', str(self.brain), 'cli', 'sonnet', 'web', 'project-1', 1, 1),
        )

    def _sql_projection(self):
        sessions_db = self.state / 'sessions.db'
        workflow_db = self.state / 'workflow.db'
        open_sources = {
            sessions_db: ExistingSQLiteSource(sessions_db, self.store._conn, self.store._lock),
            workflow_db: ExistingSQLiteSource(workflow_db, self.workflow._db, self.workflow._lock),
        }
        return SQLiteContextProjection(
            sessions_db,
            workflow_db,
            existing_sources=open_sources,
            principal_type=Principal,
            redactor=redact,
        )

    def _seed_owner_files(self):
        self.write(self.app, 'CLAUDE.md', 'Kernel owner contract.\n')
        self.write(self.state, 'user_profile.md', 'Use a concise, warm tone.')
        self.write(self.brain, 'memory/MEMORY.md', '- [Rule](facts/rule.md) - Brain rule.\n')
        self.write(self.brain, TARGET_REF, TARGET_TEXT)

    def _mark_brain_synced(self):
        sync = H.system_sync
        brain = str(self.brain)
        mirror_signature = sync._mirror_signature(self.brain / 'skills')
        self.stack.enter_context(patch.object(sync, '_SYNCED_ROOTS', {brain}))
        self.stack.enter_context(patch.object(sync, '_MIRROR_SIG', {brain: mirror_signature}))
        self.stack.enter_context(patch.object(sync, '_MIRROR_RETRY', {}))

    def save_settings(self):
        (self.state / 'settings.json').write_text(json.dumps(self.settings), encoding='utf-8')

    def write(self, root, relative, text):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode('utf-8'))
        return path

    def _sql(self, statement, parameters=()):
        self.store._conn.execute(statement, parameters)
        self.store._conn.commit()

    def _attach_file(self, row_id, path, name, pinned):
        self._sql(INSERT_SESSION_FILE, (row_id, 'session-1', path, name, pinned, 1))

    def _target_record(self):
        target_file = self.brain / TARGET_REF
        info = target_file.stat()
        content_hash = hashlib.sha256(target_file.read_bytes()).hexdigest()
        inode_identity = f':{info.st_dev}:{info.st_ino}'.encode()
        return {
            'id': 'target-1',
            'generation': 1,
            'kind': 'skill',
            'canonical_ref': TARGET_REF,
            'identity': hashlib.sha256(inode_identity).hexdigest(),
            'source_hash': content_hash,
            'protected_hash': content_hash,
            'ownership': 'user_protected',
        }

    def _collector(self):
        return D.DashboardContextCapture(
            host=H,
            sql=self.sql,
            plugins=self.plugins,
            project_root=self.app,
            state_root=self.state,
            native_user_root=self.native,
        )

    def _capture(self, *, frozen=None):
        """Capture (or revalidate `frozen`) with the clock pinned and builders trapped.

        The live builders are not replaced, since swapping a source caller is itself
        an incompleteness the collector must report. Instead a trace function raises
        if any of their code objects starts running.
        """
        with patch.object(D, '_utc_now', return_value=self.frozen_now):
            forbidden_code = _live_builder_code_ids()

            def trap_live_builders(frame, event, arg):
                if event == 'call' and id(frame.f_code) in forbidden_code:
                    raise AssertionError('ordinary prompt source caller executed')

            previous_trace = sys.gettrace()
            sys.settrace(trap_live_builders)
            try:
                collector = self._collector()
                if frozen is None:
                    return collector(self.owner, self.surface, self.targets)
                return collector.revalidate(
                    self.owner, self.surface, self.targets, frozen_capture=frozen
                )
            finally:
                sys.settrace(previous_trace)

    def _baseline(self, **kwargs):
        return self._capture(**kwargs)['baseline_context']['content']

    def test_full_capture_renders_every_protected_block_but_not_the_target(self):
        captured = self._capture()
        content = captured['baseline_context']['content']
        self.assertEqual(captured['version'], 2)
        self.assertEqual(captured['baseline_context']['coverage'], 'complete')
        # The skill router lists names only; descriptions arrive per turn.
        expected_snippets = (
            'Kernel owner contract.',
            'Use a concise, warm tone.',
            'Brain rule.',
            'Always retain this project rule.',
            'KÊNH HỘI THOẠI HIỆN TẠI',
            '23/10/2026',
            '- General: custom',
        )
        for snippet in expected_snippets:
            self.assertIn(snippet, content)
        self.assertNotIn('PRIVATE MUTABLE TARGET BODY', json.dumps(captured))
        self.assertTrue(
            any(row['role'] == 'protected' and row['kind'] == 'sql' for row in captured['sources'])
        )

    def test_long_protected_texts_are_kept_whole_past_the_old_limits(self):
        profile = ' \r\n' + 'Profile owner rule. ' * 300 + 'PROFILE TAIL\r\n '
        memory = '\r\n' + 'Brain owner rule. ' * 1500 + 'MEMORY TAIL\r\n '
        pinned = ' \r\n' + 'Pinned owner rule. ' * 200 + 'PINNED TAIL\r\n '
        self.write(self.state, 'user_profile.md', profile)
        self.write(self.brain, 'memory/MEMORY.md', memory)
        self.write(self.brain, 'rules/pinned.md', pinned)
        self._attach_file('file-1', 'rules/pinned.md', 'Pinned', 1)
        content = self._baseline()
        for long_text in (profile, memory, pinned):
            self.assertIn(long_text, content)

    def test_revalidation_ignores_only_the_clock_and_usage(self):
        self.write(
            self.state,
            'usage.json',
            '{"days":{"2026-10-23":{"anthropic-cli|sonnet":'
            '{"in":10,"out":3,"turns":1,"cost":0}}},"total":{}}',
        )
        first = self._capture()
        self.frozen_now = datetime(2030, 1, 2, tzinfo=timezone.utc)
        self.write(self.state, 'usage.json', '{"days":{},"total":{}}')
        self.assertEqual(first, self._capture(frozen=first))
        self.write(self.state, 'user_profile.md', 'A new current owner rule.')
        with self.assertRaisesRegex(ValueError, CHANGED):
            self._capture(frozen=first)

    def test_session_moved_away_or_target_edited_fails_revalidation(self):
        first = self._capture()
        move_session = "UPDATE sessions SET brain=? WHERE id='session-1'"
        self._sql(move_session, (str(self.root),))
        with self.assertRaises(PermissionError):
            self._capture(frozen=first)
        self._sql(move_session, (str(self.brain),))
        self.write(
            self.brain,
            TARGET_REF,
            '---\nname: Custom\ndescription: Perform custom work\n---\nChanged body',
        )
        sync = H.system_sync
        sync._MIRROR_SIG[str(self.brain)] = sync._mirror_signature(self.brain / 'skills')
        with self.assertRaisesRegex(ValueError, 'target_changed'):
            self._capture(frozen=first)

    def test_adaptive_context_or_a_coding_folder_is_refused(self):
        runtime = self.settings['context_runtime']
        runtime['mode'] = 'on'
        self.save_settings()
        with self.assertRaisesRegex(ValueError, 'adaptive'):
            self._capture()
        runtime['mode'] = 'off'
        self.save_settings()
        self.write(
            self.state,
            'coding.json',
            '{"version":2,"thu_muc":[],"phien":{"session-1":{"thu_muc":"folder"}}}',
        )
        with self.assertRaisesRegex(ValueError, 'coding'):
            self._capture()

    def test_brain_native_rules_are_kept_but_a_global_native_file_is_refused(self):
        native_rule = ' Full native owner instruction.\r\n '
        self.write(self.brain, '.claude/rules/owner.md', native_rule)
        self.assertIn(native_rule, self._baseline())
        self.write(self.native, 'CLAUDE.md', 'Unapproved global owner instruction')
        with self.assertRaisesRegex(ValueError, NATIVE_AMBIENT):
            self._capture()

    def test_native_auto_memory_and_import_lines_are_unsupported(self):
        projects = self.native / 'projects'
        projects.mkdir()
        with self.assertRaisesRegex(ValueError, NATIVE_AMBIENT):
            self._capture()
        projects.rmdir()
        self.write(self.brain, 'CLAUDE.md', '@../foreign-owner.md\n')
        with self.assertRaisesRegex(ValueError, 'native_import'):
            self._capture()

    def test_capture_writes_nothing_and_a_missing_memory_file_is_insufficient(self):
        listing = sorted(str(path) for path in self.root.rglob('*'))
        self._capture()
        self.assertEqual(listing, sorted(str(path) for path in self.root.rglob('*')))
        (self.brain / 'memory/MEMORY.md').unlink()
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self._capture()

    def test_unknown_files_root_or_unsynced_brain_is_not_complete(self):
        os.environ['NAOTA_FILES_ROOT'] = 'drive'
        with self.assertRaisesRegex(ValueError, 'serving'):
            self._capture()
        os.environ['NAOTA_FILES_ROOT'] = 'brain'
        H.system_sync._SYNCED_ROOTS.clear()
        with self.assertRaisesRegex(ValueError, 'sync'):
            self._capture()

    def test_permission_drift_on_a_protected_file_counts_as_a_change(self):
        first = self._capture()
        real_authority = D._authority

        def memory_acl_changed(root, relative):
            authority = real_authority(root, relative)
            if root == self.brain and relative == 'memory/MEMORY.md':
                authority[0]['acl_hash'] = 'b' * 64
            return authority

        with patch.object(D, '_authority', memory_acl_changed):
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture(frozen=first)

    def test_capture_matches_the_real_prompt_builder_on_a_warmed_brain(self):
        import workflow_runs
        from zoneinfo import ZoneInfo

        self.write(self.brain, 'rules/pinned.md', 'Pinned owner rule.')
        self._attach_file('file-1', 'rules/pinned.md', 'Pinned', 1)
        self.workflow.bat_dau(
            brain=str(self.brain),
            slug='latest',
            name='Latest Workflow',
            input='PRIVATE INPUT',
            source='dashboard',
        )
        brain = str(self.brain)
        H.system_sync._SYNCED_ROOTS.discard(brain)
        # This deliberate warm-up only writes inside the scratch brain.
        H.system_sync.ensure_synced(brain)
        H.system_sync.mirror_skills(brain)
        H.plugins_host._load_all(brain)
        language = H.lang_mod.LangDecision('vi', 'ui', 1.0, True, theo_nguoi_dung=True)
        local_now = self.frozen_now.astimezone(ZoneInfo('Asia/Ho_Chi_Minh'))
        with (
            patch.object(H, 'get_store', return_value=self.store),
            patch.object(workflow_runs, 'get_store', return_value=self.workflow),
            patch.object(H.localefmt, 'now', return_value=local_now),
            patch.object(H.context_compiler, '_DONG_HO_NOW', lambda: local_now),
        ):
            live_prompt = H.build_system_prompt(
                brain, lang=language, project_id='project-1', session_id='session-1'
            )
            live_prompt += H.channel_context.build_channel_block(
                'dashboard',
                {'session_id': 'session-1'},
                telegram_running=False,
                port=7777,
                brain_root=brain,
            )
        captured = self._capture()
        self.assertEqual(captured['baseline_context']['content'], live_prompt)
        self.assertNotIn('PRIVATE INPUT', json.dumps(captured))

    def test_many_links_are_kept_and_a_project_rule_edit_fails_revalidation(self):
        link_numbers = range(18)
        for number in link_numbers:
            self.store._conn.execute(
                INSERT_SESSION_LINK,
                (
                    f'link-{number}',
                    'session-1',
                    f'https://example.invalid/{number}',
                    f'Reference {number}',
                    0,
                    number,
                ),
            )
        self.store._conn.commit()
        first = self._capture()
        for number in link_numbers:
            self.assertIn(f'https://example.invalid/{number}', first['baseline_context']['content'])
        self._sql("UPDATE projects SET instructions='Current rule changed' WHERE id='project-1'")
        with self.assertRaisesRegex(ValueError, CHANGED):
            self._capture(frozen=first)

    def test_secret_settings_are_ignored_but_a_timezone_change_is_not(self):
        first = self._capture()
        self.settings['auth'] = {'password_hash': 'private-auth-hash'}
        self.settings['model']['openrouter_key'] = 'PRIVATE_PROVIDER_KEY'
        self.save_settings()
        self.assertEqual(first, self._capture(frozen=first))
        self.assertNotIn('PRIVATE_PROVIDER_KEY', json.dumps(first))
        self.settings['locale']['tz'] = 'UTC'
        self.save_settings()
        with self.assertRaisesRegex(ValueError, CHANGED):
            self._capture(frozen=first)

    def test_attached_case_document_is_listed_by_path_only(self):
        self.write(self.brain, 'docs/case-private.md', 'HOST PRIVATE SELECTED CASE CONTENT')
        self._attach_file('case-file', 'docs/case-private.md', 'Case document', 0)
        first = self._capture()
        self.assertIn('docs/case-private.md', first['baseline_context']['content'])
        self.assertNotIn('HOST PRIVATE SELECTED CASE CONTENT', json.dumps(first))
        self.write(self.brain, 'CLAUDE.local.md', 'New owner native instruction.')
        with self.assertRaisesRegex(ValueError, CHANGED):
            self._capture(frozen=first)

    def test_pinning_the_target_file_itself_is_an_overlap(self):
        self._attach_file('target-file', TARGET_REF, 'Candidate alias', 1)
        with self.assertRaisesRegex(ValueError, 'target_context_overlap'):
            self._capture()

    def test_session_model_pin_or_broken_usage_file_has_no_fallback(self):
        self._sql(
            "UPDATE sessions SET pinned_provider='openai-oauth',pinned_model='gpt-5' "
            "WHERE id='session-1'"
        )
        with self.assertRaisesRegex(ValueError, 'pinned_model'):
            self._capture()
        self._sql("UPDATE sessions SET pinned_provider=NULL,pinned_model=NULL WHERE id='session-1'")
        self.write(self.state, 'usage.json', 'not valid JSON')
        with self.assertRaisesRegex(ValueError, 'insufficient_source'):
            self._capture()

    def test_coding_state_of_another_session_stays_out_of_the_capture(self):
        self.write(self.state, 'coding.json', NO_CODING_SESSIONS)
        first = self._capture()
        self.write(
            self.state,
            'coding.json',
            '{"version":2,"thu_muc":[],"phien":{"foreign":{"thu_muc":"PRIVATE FOREIGN PATH"}}}',
        )
        self.assertEqual(first, self._capture(frozen=first))
        self.assertNotIn('PRIVATE FOREIGN PATH', json.dumps(self._capture()))

    def test_posix_unrelated_settings_and_coding_edits_keep_the_context(self):
        with _posix_change_time_stats():
            self.write(self.state, 'coding.json', NO_CODING_SESSIONS)
            first = self._capture()
            self.settings['api'] = {'provider_key': 'SYNTHETIC_UNRELATED_VALUE'}
            self.save_settings()
            self.write(
                self.state,
                'coding.json',
                '{"version":2,"thu_muc":[],"phien":{"foreign":{"thu_muc":"unselected"}}}',
            )
            self.assertEqual(first, self._capture(frozen=first))
            self.settings['locale']['tz'] = 'UTC'
            self.save_settings()
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture(frozen=first)

    def test_posix_sqlite_journal_in_state_folder_keeps_file_authority(self):
        bookkeeping = sqlite3.connect(self.state / 'bookkeeping.sqlite3')
        self.addCleanup(bookkeeping.close)
        bookkeeping.execute('PRAGMA journal_mode=DELETE')
        bookkeeping.execute('CREATE TABLE bookkeeping(value TEXT)')
        bookkeeping.commit()
        with _posix_change_time_stats():
            first = self._capture()
            bookkeeping.execute('BEGIN IMMEDIATE')
            bookkeeping.execute("INSERT INTO bookkeeping VALUES('host transaction')")
            try:
                self.assertTrue((self.state / 'bookkeeping.sqlite3-journal').is_file())
                self.assertEqual(first, self._capture(frozen=first))
            finally:
                bookkeeping.rollback()
            self.write(self.state, 'user_profile.md', 'Changed protected owner instruction')
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture(frozen=first)

    def test_posix_replacing_settings_with_identical_bytes_is_a_change(self):
        with _posix_change_time_stats():
            first = self._capture()
            settings_file = self.state / 'settings.json'
            twin = self.state / 'replacement.json'
            twin.write_bytes(settings_file.read_bytes())
            twin.replace(settings_file)
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture(frozen=first)

    def test_posix_acl_change_on_settings_is_a_change(self):
        with _posix_change_time_stats():
            first = self._capture()
            real_acl_hash = D._acl_hash
            settings_file = self.state / 'settings.json'

            def settings_acl_changed(path):
                return 'b' * 64 if path == settings_file else real_acl_hash(path)

            with patch.object(D, '_acl_hash', settings_acl_changed):
                with self.assertRaisesRegex(ValueError, CHANGED):
                    self._capture(frozen=first)

    def test_posix_short_lived_sibling_file_during_stat_keeps_the_context(self):
        with _posix_change_time_stats():
            first = self._capture()
            real_authority = D._authority
            sibling_writes = []

            def write_sibling_after_profile(root, relative):
                authority = real_authority(root, relative)
                if root == self.state and relative == 'user_profile.md':
                    sibling = root / 'unrelated-sqlite-journal'
                    sibling.write_bytes(b'host bookkeeping')
                    sibling.unlink()
                    sibling_writes.append(True)
                return authority

            with patch.object(D, '_authority', write_sibling_after_profile):
                self.assertEqual(first, self._capture(frozen=first))
            self.assertTrue(sibling_writes)

    def test_posix_folder_swapped_during_authority_stat_is_refused(self):
        rules_folder = self.root / 'owner-rules'
        self.write(rules_folder, 'owner.md', 'Keep this owner instruction')
        real_authority = D._authority

        def swap_folder_after_stat(selected_root, relative):
            authority = real_authority(selected_root, relative)
            rules_folder.rename(self.root / 'old-owner-rules')
            self.write(rules_folder, 'owner.md', 'Keep this owner instruction')
            return authority

        with _posix_change_time_stats(), patch.object(D, '_authority', swap_folder_after_stat):
            with self.assertRaisesRegex(ValueError, 'protected_authority_changed'):
                D._protected_authority(rules_folder, 'owner.md')

    def test_swapped_renderer_is_refused_without_being_called(self):
        renderer_calls = []
        rendering = H.main_prompt_rendering
        real_renderer = rendering.render_memory_block

        def custom_renderer(*args, **kwargs):
            renderer_calls.append(True)
            return real_renderer(*args, **kwargs) + 'Unobserved custom runtime block'

        with patch.object(rendering, 'render_memory_block', custom_renderer):
            with self.assertRaisesRegex(ValueError, 'runtime_renderer'):
                self._capture()
        self.assertEqual(renderer_calls, [])

    def test_custom_settings_reader_cannot_vouch_for_adaptive_mode(self):
        def reader_claiming_on():
            return {'context_runtime': {'mode': 'on'}}

        with patch.object(H._CONTEXT_RUNTIME, '_settings_reader', reader_claiming_on):
            with self.assertRaisesRegex(ValueError, 'runtime_reader'):
                self._capture()

    def test_pinned_copy_of_the_target_body_is_an_overlap(self):
        target_text = (self.brain / TARGET_REF).read_bytes().decode('utf-8')
        self.write(self.brain, 'docs/copy.md', target_text)
        self._attach_file('copy', 'docs/copy.md', 'Copy', 1)
        with self.assertRaisesRegex(ValueError, 'target_context_overlap'):
            self._capture()

    def test_port_telegram_or_skill_priority_drift_fails_revalidation(self):
        first = self._capture()
        with patch.dict(os.environ, {'NAOTA_PORT': '7788'}):
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture(frozen=first)
        with patch.object(H, '_TG_BOT', object()):
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture(frozen=first)
        self.write(
            self.brain,
            'Naota/skill-usage.json',
            '{"custom":{"pinned":true,"use_count":1,"last_used_at":2}}',
        )
        with self.assertRaisesRegex(ValueError, CHANGED):
            self._capture(frozen=first)

    def test_capture_builds_no_session_store_of_its_own(self):
        constructor_trap = AssertionError('SessionStore constructed')
        with patch.object(H.sessions, 'SessionStore', side_effect=constructor_trap):
            self.assertEqual(self._capture()['baseline_context']['coverage'], 'complete')

    def test_odd_surface_agent_caller_or_wrong_target_kind_is_refused(self):
        self.surface['hidden_context'] = True
        with self.assertRaisesRegex(ValueError, 'surface'):
            self._capture()
        del self.surface['hidden_context']
        self.owner = Principal('agent', 'agent-1', str(self.brain))
        with self.assertRaises((PermissionError, ValueError)):
            self._capture()
        self.owner = Principal('owner', 'owner-1', str(self.brain))
        self.targets[0]['kind'] = 'agent'
        with self.assertRaisesRegex(ValueError, 'targets'):
            self._capture()

    def test_link_added_while_the_sql_part_is_captured_is_caught(self):
        real_sql_capture = self.sql.capture
        sql_captures = []

        def add_link_after_first(*args, **kwargs):
            projection = real_sql_capture(*args, **kwargs)
            sql_captures.append(1)
            if len(sql_captures) == 1:
                self._sql(
                    INSERT_SESSION_LINK,
                    ('new-link', 'session-1', 'https://example.invalid/new', 'New', 0, 1),
                )
            return projection

        with patch.object(self.sql, 'capture', add_link_after_first):
            with self.assertRaisesRegex(ValueError, CHANGED):
                self._capture()

    def test_registered_agent_file_may_also_be_pinned_once(self):
        agent_text = '---\nname: Editor\nrole: Review\n---\nA protected owner instruction.\n'
        self.write(self.brain, 'agents/editor.md', agent_text)
        self._attach_file('agent-doc', 'agents/editor.md', 'Owner instruction', 1)
        captured = self._capture()
        self.assertIn(agent_text, captured['baseline_context']['content'])
        agent_sources = [
            row
            for row in captured['sources']
            if row['kind'] == 'file' and row['locator']['relative'] == 'agents/editor.md'
        ]
        self.assertEqual(len(agent_sources), 1)
        self.assertEqual(agent_sources[0]['role'], 'protected')

    def test_custom_claude_config_dir_is_not_the_default_worker_home(self):
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.native)}):
            with self.assertRaisesRegex(ValueError, 'native_ambient_root'):
                self._capture()

    def test_new_native_user_folders_fail_revalidation(self):
        first = self._capture()
        for folder_name in ('skills', 'agents', 'plugins', 'commands', 'output-styles'):
            with self.subTest(directory=folder_name):
                folder = self.native / folder_name
                folder.mkdir()
                planted = folder / 'private-native-source.md'
                planted.write_text('NATIVE PRIVATE SENTINEL', encoding='utf-8')
                try:
                    with self.assertRaisesRegex(ValueError, NATIVE_AMBIENT):
                        self._capture(frozen=first)
                finally:
                    planted.unlink()
                    folder.rmdir()

    def test_ancestor_or_unknown_brain_native_folders_are_refused_but_mirrors_are_fine(self):
        H.system_sync._MIRROR_SIG.clear()
        H.system_sync.mirror_skills(str(self.brain))
        self.assertEqual(self._capture()['baseline_context']['coverage'], 'complete')
        # Move the user home elsewhere so the ancestor folder is a separate source.
        self.native = self.root / 'other-home' / '.claude'
        self.native.mkdir(parents=True)
        self.stack.enter_context(patch.object(Path, 'home', return_value=self.native.parent))
        ancestor_skills = self.root / '.claude' / 'skills'
        ancestor_skills.mkdir()
        try:
            with self.assertRaisesRegex(ValueError, NATIVE_AMBIENT):
                self._capture()
        finally:
            ancestor_skills.rmdir()
        for folder_name in ('agents', 'commands', 'plugins', 'output-styles'):
            folder = self.brain / '.claude' / folder_name
            folder.mkdir()
            try:
                with self.assertRaisesRegex(ValueError, NATIVE_AMBIENT):
                    self._capture()
            finally:
                folder.rmdir()

    def test_replaced_prompt_builder_is_refused_without_being_run(self):
        with patch.object(D, '_utc_now', return_value=self.frozen_now):
            collector = self._collector()
            first = collector(self.owner, self.surface, self.targets)
            builder_calls = []

            def different_builder(*args, **kwargs):
                builder_calls.append(True)
                return 'EXTRA ACTIVE OWNER CONTRACT'

            with patch.object(H, 'build_system_prompt', different_builder):
                with self.assertRaisesRegex(ValueError, 'runtime'):
                    collector.revalidate(
                        self.owner, self.surface, self.targets, frozen_capture=first
                    )
            self.assertEqual(builder_calls, [])

    def test_replaced_source_helpers_are_refused_without_being_run(self):
        first = self._capture()
        helper_calls = []

        def different_helper(*args, **kwargs):
            helper_calls.append(True)
            return 'EXTRA ACTIVE OWNER CONTRACT'

        helper_names = (
            '_project_block',
            '_session_block',
            '_gather_capabilities',
            '_skill_router_block',
            '_safe_serve_path',
        )
        for helper_name in helper_names:
            with self.subTest(helper=helper_name), patch.object(H, helper_name, different_helper):
                with self.assertRaisesRegex(ValueError, 'runtime'):
                    self._capture(frozen=first)
        self.assertEqual(helper_calls, [])


if __name__ == '__main__':
    unittest.main()
