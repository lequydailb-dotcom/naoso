"""Task skill scopes for an ordinary owner turn, built on real stores.

The owner turn, the context runtime row and the M0 improvement store are all
real; only the skill file is synthetic, and spawning any process fails. A scope
freezes the skill inventory for one task and pins a body the first time it is
read, so later edits only reach the next task.

test_improvement_task_skill_consumers and test_improvement_task_skill_turn borrow
setUp, new_turn, restart_rounds, close_realms, open and events from this case,
along with the attributes those set (m, brain, owner, assets, registry, runtime,
path, header, original, trace, turn).
"""

from _paths import ROOT, SERVER  # noqa: F401

import contextvars
import copy
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from unittest.mock import patch

from cryptography.fernet import Fernet
from capability_registry import CapabilityRegistry
import context_runtime as CR
import improvement_store as IM
from improvement_blobs import AssetUnavailable, RevisionBlobs
from resonance_store import GoalStore, Principal
import skill_router
import turn_context as TC

SKILL_HEADER = (
    b'---\r\nname: Owner report\r\nname_en: English report\r\n'
    b'description: Bao cao du lieu\r\ndescription_en: Summarize selected rows\r\n'
    b'group: Reports\r\nlearn_lock: true\r\n---\r\n'
)
SESSION = 'session-owner'


class JobSkillRealmTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_task_skill_scope'),
            'actual owned ordinary task skill snapshot missing',
        )
        self.m = importlib.import_module('improvement_task_skill_scope')
        scratch = tempfile.TemporaryDirectory(prefix='tss-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.brain = self.root / 'brain'
        self.brain.mkdir()
        self.owner = Principal('owner', 'owner', str(self.brain))

        # Encrypted blob storage with a marker prefix, so tests can tell sealed text apart.
        cipher = Fernet(Fernet.generate_key())
        blobs = RevisionBlobs(
            self.root / 'assets',
            encrypt=lambda text: 'enc:' + cipher.encrypt(text.encode()).decode(),
            decrypt=lambda text: cipher.decrypt(text.removeprefix('enc:').encode()).decode(),
        )
        self.assets = IM.ImprovementStore(GoalStore(self.root / 'm0.db'), blobs)
        IM.ensure(self.assets.store)
        self.registry = CapabilityRegistry(self.root / 'registry')
        self.addCleanup(self.registry.close)
        self.enterContext(patch('capability_registry.get_registry', return_value=self.registry))
        self.runtime = CR.ObserveRuntime(
            self.root / 'runtime', settings_reader=lambda: {'context_runtime': {'mode': 'observe'}}
        )
        self.addCleanup(self.runtime.close)

        self.path = self.brain / 'skills' / 'report' / 'SKILL.md'
        self.path.parent.mkdir(parents=True)
        self.header = SKILL_HEADER
        self.original = self.header + b'Private original body.\r\n'
        self.path.write_bytes(self.original)

        self.bound_turns = []
        self.trace, self.turn = self.new_turn()
        self.opened_scopes = []
        self.addCleanup(self.close_realms)
        self.addCleanup(self.restart_rounds)
        for blocked in ('subprocess.run', 'subprocess.Popen'):
            self.enterContext(
                patch(blocked, side_effect=AssertionError('No native/model/account commands'))
            )

    def new_turn(self):
        """Start a fresh owner turn: a runtime trace plus a bound dashboard turn context."""
        trace = self.runtime.start_turn(SESSION, str(self.brain), 'dashboard')
        self.assertIsNotNone(trace)
        trace_token = CR.bind_trace(trace)
        turn_token = TC.bind(
            TC.make(
                'dashboard',
                chat_id=SESSION,
                la_chu=True,
                session_id=SESSION,
                message_id=len(self.bound_turns) + 1,
            )
        )
        self.bound_turns.append((turn_token, trace_token))
        return trace, turn_token

    def restart_rounds(self):
        # Unbind newest first so each reset restores the value it replaced.
        for turn_token, trace_token in reversed(self.bound_turns):
            TC.reset(turn_token)
            CR.reset_trace(trace_token)
        self.bound_turns.clear()

    def close_realms(self):
        for scope in self.opened_scopes:
            scope.close()

    def open(self, **changes):
        assets = changes.pop('assets', self.assets)
        principal = changes.pop('principal', self.owner)
        options = {'turn_token': self.turn, 'runtime': self.runtime, 'trace': self.trace}
        options.update(changes)
        scope = self.m.TaskSkillScope.open(assets, principal, **options)
        self.opened_scopes.append(scope)
        return scope

    def events(self, operation):
        with closing(self.assets.store._conn()) as conn:
            rows = conn.execute('SELECT * FROM improvement_events WHERE operation=?', (operation,))
            return [dict(row) for row in rows]

    # Opening a scope ------------------------------------------------------------

    def test_real_factory_freezes_translations_and_defensive_private_projection_without_registry_write(
        self,
    ):
        revision_before = self.registry.revision(self.brain)
        scope = self.open()
        english = scope.manifests(lang='en')
        self.assertEqual(english[0]['name'], 'English report')
        self.assertEqual(english[0]['description'], 'Summarize selected rows')
        self.assertEqual(scope.manifests()[0]['description'], 'Bao cao du lieu')
        # The caller gets a copy; editing it cannot change the frozen inventory.
        english[0]['name'] = 'caller mutation'
        self.assertEqual(scope.manifests(lang='en')[0]['name'], 'English report')
        self.assertEqual(len(scope.inventory_hash), 64)
        self.assertIn(scope.inventory_hash, scope.registry_revision)
        self.assertEqual(self.registry.revision(self.brain), revision_before)
        self.assertEqual(len(self.events('ordinary_task_skill_scope')), 1)
        self.assertEqual(
            self.events('ordinary_task_skill_asset'), [], 'discovery must not pin any body'
        )

    def test_factory_refuses_public_dict_fake_token_foreign_owner_and_noncurrent_trace(self):
        forged_token = TC.Token(None, self.turn._binding)
        refused_overrides = (
            {'turn_token': TC.current()},
            {'turn_token': forged_token},
            {'trace': copy.copy(self.trace)},
            {'principal': Principal('agent', 'owner', str(self.brain))},
            {'principal': Principal('owner', 'owner', str(self.root / 'foreign'))},
        )
        for override in refused_overrides:
            with self.subTest(changes=list(override)), self.assertRaises(self.m.ScopeUnavailable):
                self.open(**override)
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    def test_actual_running_task_step_brain_session_rows_are_required(self):
        tampered_rows = (
            ('runtime_tasks', self.trace.task_id, 'status', 'COMPLETED'),
            ('runtime_tasks', self.trace.task_id, 'brain', str(self.root / 'foreign')),
            ('runtime_tasks', self.trace.task_id, 'session_id', 'foreign'),
            ('runtime_steps', self.trace.step_id, 'status', 'COMPLETED'),
            ('runtime_steps', self.trace.step_id, 'task_id', 'foreign'),
        )
        for table, row_id, column, foreign_value in tampered_rows:
            with self.runtime._lock:
                db = self.runtime._conn()
                saved = db.execute(
                    f'SELECT {column} FROM {table} WHERE id=?', (row_id,)
                ).fetchone()[0]
                # task_id is a foreign key, so point it at a real other task.
                if column == 'task_id':
                    foreign_value = self.runtime.start_turn(
                        'other', str(self.brain), 'dashboard'
                    ).task_id
                with db:
                    db.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (foreign_value, row_id))
            try:
                with (
                    self.subTest(table=table, column=column),
                    self.assertRaises(self.m.ScopeUnavailable),
                ):
                    self.open()
            finally:
                with self.runtime._lock, db:
                    db.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (saved, row_id))

    def test_actual_external_skill_symlink_refuses_scope_capture(self):
        outside = self.root / 'outside.md'
        outside.write_bytes(self.original)
        self.path.unlink()
        try:
            self.path.symlink_to(outside)
        except OSError as error:
            self.skipTest('file symlink unavailable: ' + str(getattr(error, 'winerror', None)))
        with self.assertRaises(self.m.ScopeUnavailable):
            self.open()
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    def test_inventory_reads_only_bounded_descriptor_header_without_pinning_body(self):
        self.path.write_bytes(self.header + b'SECRET_BODY_' * 10000)
        read_sizes = []
        real_open = self.m.open_skill_source

        @contextmanager
        def recording_open(*args):
            with real_open(*args) as handle:

                class SizeRecordingReader:
                    def fileno(self):
                        return handle.fileno()

                    def read(self, count=-1):
                        read_sizes.append(count)
                        return handle.read(count)

                yield SizeRecordingReader()

        with patch.object(self.m, 'open_skill_source', recording_open):
            self.open()
        self.assertTrue(read_sizes)
        self.assertTrue(all(0 < count <= 16384 for count in read_sizes), read_sizes)
        self.assertEqual(self.events('ordinary_task_skill_asset'), [])

    # Reading and pinning a body -------------------------------------------------

    def test_selected_body_edit_keeps_exact_first_bytes_and_next_actual_task_reads_new_bytes(self):
        scope = self.open()
        first_read = scope.read('report')
        self.assertEqual(first_read.content, self.original)
        self.assertEqual(first_read.content_hash, hashlib.sha256(self.original).hexdigest())
        edited = self.header + b'New ordinary baseline body.\r\n'
        self.path.write_bytes(edited)
        self.assertEqual(scope.read('report'), first_read)
        self.assertEqual(
            self.open().read('report'),
            first_read,
            'second facade of same actual task shares durable first pin',
        )
        self.trace, self.turn = self.new_turn()
        self.assertEqual(self.open().read('report').content, edited)

    def test_unselected_header_drift_or_expected_manifest_mismatch_refuses_without_body_pin(self):
        scope = self.open()
        manifest = scope.manifests()[0]
        with self.assertRaises(self.m.ScopeUnavailable):
            scope.read('report', expected_manifest={**manifest, 'frontmatter_hash': 'f' * 64})
        self.path.write_bytes(self.original.replace(b'Bao cao du lieu', b'Changed objective'))
        with self.assertRaises(self.m.ScopeUnavailable):
            scope.read('report')
        self.assertEqual(self.events('ordinary_task_skill_asset'), [])

    def test_disabled_and_source_precedence_changes_refuse_even_after_body_was_pinned(self):
        scope = self.open()
        scope.read('report')
        disabled = self.brain / 'skills' / '.disabled' / 'report'
        disabled.mkdir(parents=True)
        self.path.replace(disabled / 'SKILL.md')
        claude_copy = self.brain / '.claude' / 'skills' / 'report'
        claude_copy.mkdir(parents=True)
        (claude_copy / 'SKILL.md').write_bytes(self.original)
        with self.assertRaises(self.m.ScopeUnavailable):
            scope.read('report')

    def test_same_scope_concurrent_reads_commit_one_encrypted_pin_and_cold_receipt_authenticates_blob(
        self,
    ):
        scope = self.open()
        contexts = [contextvars.copy_context(), contextvars.copy_context()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            reads = list(pool.map(lambda context: context.run(scope.read, 'report'), contexts))
        self.assertEqual(reads[0], reads[1])
        pins = self.events('ordinary_task_skill_asset')
        self.assertEqual(len(pins), 1)
        self.assertNotIn('Private original body', pins[0]['result_json'])
        pin = json.loads(pins[0]['result_json'])
        stored_blob = self.assets.blobs._path(self.owner.brain_id, pin['blob_hash']).read_text()
        self.assertTrue(stored_blob.startswith('enc:'))
        self.assertNotIn('Private original body', stored_blob)
        scope.close()
        receipt = self.m.TaskSkillScope.read_receipt(
            self.assets, self.owner, scope.scope_id, 'report'
        )
        self.assertEqual(receipt['content_hash'], reads[0].content_hash)
        # Without the blob the receipt alone cannot vouch for the content.
        self.assets.blobs._path(self.owner.brain_id, receipt['content_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            self.m.TaskSkillScope.read_receipt(self.assets, self.owner, scope.scope_id, 'report')

    def test_turn_revoked_during_pin_encryption_cannot_publish_asset_event(self):
        scope = self.open()
        real_write = self.assets.blobs.write

        def write_then_end_turn(brain, content):
            blob_hash = real_write(brain, content)
            if content == self.original:
                self.turn._binding.alive = False
            return blob_hash

        with patch.object(self.assets.blobs, 'write', side_effect=write_then_end_turn):
            with self.assertRaises(self.m.ScopeUnavailable):
                scope.read('report')
        self.assertEqual(self.events('ordinary_task_skill_asset'), [])

    # Lifetime and binding -------------------------------------------------------

    def test_dead_turn_completed_runtime_and_mutated_trace_cannot_read_bound_scope(self):
        scope = self.open()
        scope.read('report')
        self.runtime.finish(self.trace)
        with self.assertRaises(self.m.ScopeUnavailable):
            scope.read('report')
        self.trace, self.turn = self.new_turn()
        next_scope = self.open()
        real_session = self.trace.session_id
        self.trace.session_id = 'foreign'
        try:
            with self.assertRaises(self.m.ScopeUnavailable):
                next_scope.manifests()
        finally:
            self.trace.session_id = real_session
        self.turn._binding.alive = False
        with self.assertRaises(self.m.ScopeUnavailable):
            next_scope.read('report')

    def test_private_binding_is_foreign_closed_or_dead_not_unbound_fallback(self):
        self.assertIsNone(self.m.current(self.brain))
        scope = self.open()
        token = self.m.bind(scope)
        try:
            self.assertIs(self.m.current(self.brain), scope)
            with self.assertRaises(self.m.ScopeUnavailable):
                self.m.current(self.root / 'other')
            copied_context = contextvars.copy_context()
            scope.close()
            with self.assertRaises(self.m.ScopeUnavailable):
                copied_context.run(self.m.current, self.brain)
        finally:
            self.m.reset(token)
        self.assertIsNone(self.m.current(self.brain))

    def test_interleaved_task_languages_have_distinct_private_revisions_without_global_refresh(
        self,
    ):
        first_scope = self.open()
        first_context = contextvars.copy_context()
        self.path.write_bytes(self.original.replace(b'English report', b'Other English name'))
        self.trace, self.turn = self.new_turn()
        second_scope = self.open()
        self.assertNotEqual(first_scope.inventory_hash, second_scope.inventory_hash)
        self.assertEqual(
            first_context.run(first_scope.manifests, lang='en')[0]['name'], 'English report'
        )
        self.assertEqual(second_scope.manifests(lang='en')[0]['name'], 'Other English name')
        self.assertEqual(
            first_context.run(first_scope.manifests)[0]['description'],
            second_scope.manifests()[0]['description'],
        )


if __name__ == '__main__':
    unittest.main()
