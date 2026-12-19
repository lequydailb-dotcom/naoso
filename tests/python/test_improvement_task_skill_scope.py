"""Skill snapshots for an ordinary owner task, built from the real runtime, turn and M0
stores. No model, provider or native process is ever started.

Two other test files borrow setUp, new_turn, reset_turns, close_scopes, open and events
from TaskSkillScopeTests as plain functions, so those methods may only call each other
and module-level helpers, and the attribute names they set must stay as they are."""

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
import skill_router  # noqa: F401
import turn_context as TC

SKILL_HEADER = (
    b'---\r\nname: Owner report\r\nname_en: English report\r\n'
    b'description: Bao cao du lieu\r\ndescription_en: Summarize selected rows\r\n'
    b'group: Reports\r\nlearn_lock: true\r\n---\r\n'
)
SESSION = 'session-owner'
NO_PROCESS_MESSAGE = 'No native/model/account commands'
HEADER_READ_LIMIT = 16384


def encrypted_blob_store(folder):
    """Revision blobs sealed with a fresh Fernet key, tagged so the test can spot ciphertext."""
    cipher = Fernet(Fernet.generate_key())

    def seal(text):
        return 'enc:' + cipher.encrypt(text.encode()).decode()

    def unseal(text):
        return cipher.decrypt(text.removeprefix('enc:').encode()).decode()

    return RevisionBlobs(folder, encrypt=seal, decrypt=unseal)


def owner_turn_context(message_number):
    return TC.make(
        'dashboard',
        chat_id=SESSION,
        la_chu=True,
        session_id=SESSION,
        message_id=message_number,
    )


class TaskSkillScopeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_task_skill_scope'),
            'actual owned ordinary task skill snapshot missing',
        )
        self.m = importlib.import_module('improvement_task_skill_scope')
        workdir = tempfile.TemporaryDirectory(prefix='tss-')
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)

        self.brain = self.root / 'brain'
        self.brain.mkdir()
        self.owner = Principal('owner', 'owner', str(self.brain))
        self.header = SKILL_HEADER
        self.original = self.header + b'Private original body.\r\n'
        self.path = self.brain / 'skills' / 'report' / 'SKILL.md'
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.original)

        self.assets = IM.ImprovementStore(
            GoalStore(self.root / 'm0.db'), encrypted_blob_store(self.root / 'assets')
        )
        IM.ensure(self.assets.store)
        self.registry = CapabilityRegistry(self.root / 'registry')
        self.addCleanup(self.registry.close)
        self.enterContext(patch('capability_registry.get_registry', return_value=self.registry))
        observe_only = {'context_runtime': {'mode': 'observe'}}
        self.runtime = CR.ObserveRuntime(
            self.root / 'runtime', settings_reader=lambda: observe_only
        )
        self.addCleanup(self.runtime.close)

        self.turns = []
        self.scopes = []
        self.trace, self.turn = self.new_turn()
        self.addCleanup(self.close_scopes)
        self.addCleanup(self.reset_turns)
        # Any attempt to spawn a process means the snapshot reached for a real engine.
        for spawner in ('subprocess.run', 'subprocess.Popen'):
            self.enterContext(patch(spawner, side_effect=AssertionError(NO_PROCESS_MESSAGE)))

    def new_turn(self):
        """Start a runtime step plus a bound owner turn; both are undone by reset_turns."""
        trace = self.runtime.start_turn(SESSION, str(self.brain), 'dashboard')
        self.assertIsNotNone(trace)
        trace_token = CR.bind_trace(trace)
        turn = TC.bind(owner_turn_context(len(self.turns) + 1))
        self.turns.append((turn, trace_token))
        return trace, turn

    def reset_turns(self):
        while self.turns:
            turn, trace_token = self.turns.pop()
            TC.reset(turn)
            CR.reset_trace(trace_token)

    def close_scopes(self):
        for opened in self.scopes:
            opened.close()

    def open(self, **overrides):
        assets = overrides.pop('assets', self.assets)
        principal = overrides.pop('principal', self.owner)
        bindings = dict(turn_token=self.turn, runtime=self.runtime, trace=self.trace)
        bindings.update(overrides)
        opened = self.m.TaskSkillScope.open(assets, principal, **bindings)
        self.scopes.append(opened)
        return opened

    def events(self, operation):
        query = 'SELECT * FROM improvement_events WHERE operation=?'
        with closing(self.assets.store._conn()) as m0_db:
            return [dict(row) for row in m0_db.execute(query, (operation,))]

    def set_runtime_column(self, table, row_id, column, value):
        """Overwrite one runtime row field and return what was there before."""
        with self.runtime._lock:
            connection = self.runtime._conn()  # the runtime keeps one shared connection
            previous = connection.execute(
                f'SELECT {column} FROM {table} WHERE id=?', (row_id,)
            ).fetchone()[0]
            with connection:
                connection.execute(f'UPDATE {table} SET {column}=? WHERE id=?', (value, row_id))
        return previous

    def body_pin_events(self):
        return self.events('ordinary_task_skill_asset')

    def scope_events(self):
        return self.events('ordinary_task_skill_scope')

    def test_manifests_are_translated_frozen_and_copied_without_touching_the_registry(
        self,
    ):
        registry_before = self.registry.revision(self.brain)
        skill_scope = self.open()
        english = skill_scope.manifests(lang='en')
        self.assertEqual(english[0]['name'], 'English report')
        self.assertEqual(english[0]['description'], 'Summarize selected rows')
        self.assertEqual(skill_scope.manifests()[0]['description'], 'Bao cao du lieu')
        # Editing the returned list must not reach the frozen snapshot.
        english[0]['name'] = 'caller mutation'
        self.assertEqual(skill_scope.manifests(lang='en')[0]['name'], 'English report')
        self.assertEqual(len(skill_scope.inventory_hash), 64)
        self.assertIn(skill_scope.inventory_hash, skill_scope.registry_revision)
        self.assertEqual(self.registry.revision(self.brain), registry_before)
        self.assertEqual(len(self.scope_events()), 1)
        self.assertEqual(self.body_pin_events(), [], 'discovery must not pin any body')

    def test_open_refuses_forged_tokens_copied_traces_and_other_principals(self):
        forged_token = TC.Token(None, self.turn._binding)
        refused_overrides = (
            {'turn_token': TC.current()},
            {'turn_token': forged_token},
            {'trace': copy.copy(self.trace)},
            {'principal': Principal('agent', 'owner', str(self.brain))},
            {'principal': Principal('owner', 'owner', str(self.root / 'foreign'))},
        )
        for overrides in refused_overrides:
            with (
                self.subTest(changes=list(overrides)),
                self.assertRaises(self.m.ScopeUnavailable),
            ):
                self.open(**overrides)
        self.assertEqual(self.scope_events(), [])

    def test_open_needs_the_live_task_and_step_rows_of_this_brain_and_session(self):
        task_id, step_id = self.trace.task_id, self.trace.step_id
        tampering = (
            ('runtime_tasks', task_id, 'status', 'COMPLETED'),
            ('runtime_tasks', task_id, 'brain', str(self.root / 'foreign')),
            ('runtime_tasks', task_id, 'session_id', 'foreign'),
            ('runtime_steps', step_id, 'status', 'COMPLETED'),
            ('runtime_steps', step_id, 'task_id', None),
        )
        for table, row_id, column, wrong_value in tampering:
            if column == 'task_id':
                # The foreign key needs a task that really exists, just not ours.
                wrong_value = self.runtime.start_turn('other', str(self.brain), 'dashboard').task_id
            saved = self.set_runtime_column(table, row_id, column, wrong_value)
            try:
                with (
                    self.subTest(table=table, column=column),
                    self.assertRaises(self.m.ScopeUnavailable),
                ):
                    self.open()
            finally:
                self.set_runtime_column(table, row_id, column, saved)

    def test_first_read_is_pinned_for_the_task_and_a_new_task_sees_the_edit(self):
        skill_scope = self.open()
        pinned = skill_scope.read('report')
        self.assertEqual(pinned.content, self.original)
        self.assertEqual(pinned.content_hash, hashlib.sha256(self.original).hexdigest())
        edited_body = self.header + b'New ordinary baseline body.\r\n'
        self.path.write_bytes(edited_body)
        self.assertEqual(skill_scope.read('report'), pinned)
        self.assertEqual(
            self.open().read('report'),
            pinned,
            'second facade of same actual task shares durable first pin',
        )
        self.trace, self.turn = self.new_turn()
        self.assertEqual(self.open().read('report').content, edited_body)

    def test_header_drift_or_a_wrong_expected_manifest_blocks_the_read(self):
        skill_scope = self.open()
        manifest = skill_scope.manifests()[0]
        with self.assertRaises(self.m.ScopeUnavailable):
            skill_scope.read('report', expected_manifest={**manifest, 'frontmatter_hash': 'f' * 64})
        self.path.write_bytes(self.original.replace(b'Bao cao du lieu', b'Changed objective'))
        with self.assertRaises(self.m.ScopeUnavailable):
            skill_scope.read('report')
        self.assertEqual(self.body_pin_events(), [])

    def test_disabling_the_skill_or_shadowing_it_blocks_even_a_pinned_read(self):
        skill_scope = self.open()
        skill_scope.read('report')
        disabled_folder = self.brain / 'skills' / '.disabled' / 'report'
        disabled_folder.mkdir(parents=True)
        self.path.replace(disabled_folder / 'SKILL.md')
        mirror_folder = self.brain / '.claude' / 'skills' / 'report'
        mirror_folder.mkdir(parents=True)
        (mirror_folder / 'SKILL.md').write_bytes(self.original)
        with self.assertRaises(self.m.ScopeUnavailable):
            skill_scope.read('report')

    def test_finished_task_tampered_trace_or_dead_turn_cannot_use_a_scope(self):
        first_scope = self.open()
        first_scope.read('report')
        self.runtime.finish(self.trace)
        with self.assertRaises(self.m.ScopeUnavailable):
            first_scope.read('report')

        self.trace, self.turn = self.new_turn()
        second_scope = self.open()
        real_session = self.trace.session_id
        self.trace.session_id = 'foreign'
        try:
            with self.assertRaises(self.m.ScopeUnavailable):
                second_scope.manifests()
        finally:
            self.trace.session_id = real_session

        self.turn._binding.alive = False
        with self.assertRaises(self.m.ScopeUnavailable):
            second_scope.read('report')

    def test_bound_scope_lookup_fails_closed_for_other_brains_and_closed_scopes(self):
        self.assertIsNone(self.m.current(self.brain))
        skill_scope = self.open()
        binding = self.m.bind(skill_scope)
        try:
            self.assertIs(self.m.current(self.brain), skill_scope)
            with self.assertRaises(self.m.ScopeUnavailable):
                self.m.current(self.root / 'other')
            snapshot_context = contextvars.copy_context()
            skill_scope.close()
            with self.assertRaises(self.m.ScopeUnavailable):
                snapshot_context.run(self.m.current, self.brain)
        finally:
            self.m.reset(binding)
        self.assertIsNone(self.m.current(self.brain))

    def test_parallel_reads_store_one_sealed_pin_and_receipt_checks_the_blob(
        self,
    ):
        skill_scope = self.open()
        thread_contexts = [contextvars.copy_context() for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(
                workers.map(lambda ctx: ctx.run(skill_scope.read, 'report'), thread_contexts)
            )
        self.assertEqual(results[0], results[1])
        pin_events = self.body_pin_events()
        self.assertEqual(len(pin_events), 1)
        self.assertNotIn('Private original body', pin_events[0]['result_json'])
        recorded = json.loads(pin_events[0]['result_json'])
        blob_file = self.assets.blobs._path(self.owner.brain_id, recorded['blob_hash'])
        stored_text = blob_file.read_text()
        self.assertTrue(stored_text.startswith('enc:'))
        self.assertNotIn('Private original body', stored_text)

        skill_scope.close()
        read_receipt = self.m.TaskSkillScope.read_receipt
        receipt = read_receipt(self.assets, self.owner, skill_scope.scope_id, 'report')
        self.assertEqual(receipt['content_hash'], results[0].content_hash)
        self.assets.blobs._path(self.owner.brain_id, receipt['content_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            read_receipt(self.assets, self.owner, skill_scope.scope_id, 'report')

    def test_inventory_reads_a_small_header_window_and_pins_no_body(self):
        self.path.write_bytes(self.header + b'SECRET_BODY_' * 10000)
        requested_sizes = []
        real_open_source = self.m.open_skill_source

        @contextmanager
        def counting_open(*args):
            with real_open_source(*args) as handle:

                class SizeRecorder:
                    def fileno(self):
                        return handle.fileno()

                    def read(self, count=-1):
                        requested_sizes.append(count)
                        return handle.read(count)

                yield SizeRecorder()

        with patch.object(self.m, 'open_skill_source', counting_open):
            self.open()
        self.assertTrue(requested_sizes)
        self.assertTrue(
            all(0 < size <= HEADER_READ_LIMIT for size in requested_sizes), requested_sizes
        )
        self.assertEqual(self.body_pin_events(), [])

    def test_skill_file_symlinked_outside_the_brain_blocks_the_scope(self):
        outside = self.root / 'outside.md'
        outside.write_bytes(self.original)
        self.path.unlink()
        try:
            self.path.symlink_to(outside)
        except OSError as error:
            self.skipTest('file symlink unavailable: ' + str(getattr(error, 'winerror', None)))
        with self.assertRaises(self.m.ScopeUnavailable):
            self.open()
        self.assertEqual(self.scope_events(), [])

    def test_turn_ending_while_the_pin_is_sealed_publishes_no_event(self):
        skill_scope = self.open()
        real_write = self.assets.blobs.write

        def write_then_end_turn(brain, content):
            digest = real_write(brain, content)
            if content == self.original:
                self.turn._binding.alive = False
            return digest

        with (
            patch.object(self.assets.blobs, 'write', side_effect=write_then_end_turn),
            self.assertRaises(self.m.ScopeUnavailable),
        ):
            skill_scope.read('report')
        self.assertEqual(self.body_pin_events(), [])

    def test_two_tasks_keep_their_own_names_without_a_global_refresh(
        self,
    ):
        earlier_scope = self.open()
        earlier_context = contextvars.copy_context()
        self.path.write_bytes(self.original.replace(b'English report', b'Other English name'))
        self.trace, self.turn = self.new_turn()
        later_scope = self.open()
        self.assertNotEqual(earlier_scope.inventory_hash, later_scope.inventory_hash)
        self.assertEqual(
            earlier_context.run(earlier_scope.manifests, lang='en')[0]['name'], 'English report'
        )
        self.assertEqual(later_scope.manifests(lang='en')[0]['name'], 'Other English name')
        self.assertEqual(
            earlier_context.run(earlier_scope.manifests)[0]['description'],
            later_scope.manifests()[0]['description'],
        )


if __name__ == '__main__':
    unittest.main()
