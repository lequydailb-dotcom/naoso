"""The private recipe snapshot built on the extracted Library, in a throwaway owner root.

Each test gets its own snapshot directory and checks what is written, what is read back and
what is refused, including the cases where the vendored Library misbehaves underneath.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ast
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

# Point every state folder NAOTA might touch at a fresh temporary tree before the module loads.
TEST_ROOT = Path(tempfile.mkdtemp(prefix='recipe-tests-'))
STATE_FOLDERS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}
for variable, folder in STATE_FOLDERS.items():
    os.environ[variable] = str(TEST_ROOT / folder)

if importlib.util.find_spec('improvement_recipe_snapshot'):
    import improvement_recipe_snapshot as snapshot_module
else:
    snapshot_module = None

VENDOR_VERBS = ('add', 'rebuild_index', 'tree_of', 'retain', 'forget')
VERDICTS = ('helped', 'hurt', 'no_observed_effect', 'confounded', 'untested')


def sha_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def snapshot_identity(**overrides):
    identity = {
        'brain_id': 'private-brain-name',
        'scope_hash': sha_text('scope'),
        'engine_config_hash': sha_text('engine'),
        'language': 'vi',
    }
    identity.update(overrides)
    return identity


def recipe(number=1, verdict='untested'):
    return {
        'recipe_id': f'recipe_{number}',
        'manifest_hash': sha_text(str(number)),
        'cue': 'Khi cần kiểm tra',
        'procedure': 'Đọc đầu vào.\nGiữ bằng chứng.\r\nXong.\n',
        'evidence_summary': 'Only the supplied observation.',
        'verdict': verdict,
        'confidence_basis': 'Fixture observation; no causal upgrade.',
    }


def recipe_with(**fields):
    return [dict(recipe(), **fields)]


def invalid_replacements():
    """Every input `replace` must refuse, each paired with nothing else wrong."""
    not_a_list = ['NO_ENTRY', 'Use a method', {}]
    bad_shapes = [[recipe()] * 2, [recipe(n) for n in range(4)]]
    bad_fields = [
        {'manifest_hash': 'A' * 64},
        {'verdict': 'proved'},
        {'surface': {}},
        {'root': 'C:/outside'},
        {'cue': '\0'},
        {'cue': 'é' * 501},
        {'procedure': 'a' * 16385},
        {'evidence_summary': 'a' * 8193},
        {'confidence_basis': 'a' * 4097},
        {'procedure': 'Bearer abcdefghijklmnop'},
        {'cue': 'deterministic_eval_summary'},
        {'evidence_summary': '"passed_count"'},
    ]
    escaping_ids = ['../out', 'C:\\escape', '\\\\host\\share', 'x:ads', '\\\\?\\C:\\x', '/tmp/x']
    return (
        not_a_list
        + bad_shapes
        + [recipe_with(**fields) for fields in bad_fields]
        + [recipe_with(recipe_id=recipe_id) for recipe_id in escaping_ids]
    )


def top_level_definitions(module_tree):
    """Name -> node for top-level defs, classes and simple (annotated) assignments.

    Filled in three passes so a name bound both ways resolves the same way every time:
    assignments win over defs, annotated assignments win over both.
    """
    body = module_tree.body
    by_name = {}
    by_name.update(
        (node.name, node) for node in body if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    )
    by_name.update(
        (node.targets[0].id, node)
        for node in body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    )
    by_name.update(
        (node.target.id, node)
        for node in body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    )
    return by_name


def definition_source(lines, node):
    """The raw bytes of one definition, decorators included."""
    decorators = getattr(node, 'decorator_list', [])
    first_line = min([node.lineno] + [decorator.lineno for decorator in decorators])
    return b''.join(lines[first_line - 1 : node.end_lineno])


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            snapshot_module, 'The actual Library private snapshot is not implemented'
        )
        self.snapshot = snapshot_module.RecipeSnapshot(**snapshot_identity())
        self.addCleanup(self.snapshot.close)

    def assert_refused(self, action, error=RuntimeError):
        with self.assertRaises(error):
            action()

    def assert_unusable(self):
        for action in (self.snapshot.read, lambda: self.snapshot.replace([])):
            self.assert_refused(action)

    def test_actual_add_tree_index_and_unicode_are_read_back(self):
        original = recipe()
        published = self.snapshot.replace([original])
        self.assertEqual(published, self.snapshot.read())
        self.assertEqual(
            set(published),
            {
                'snapshot_hash',
                'entries',
                'index_text',
                'coverage',
                'authority_status',
                'business_proof',
            },
        )
        self.assertEqual(published['coverage'], 'derived_snapshot')
        self.assertEqual(published['authority_status'], 'not_checked')
        self.assertIs(published['business_proof'], False)

        stored = published['entries'][0]
        self.assertEqual({field: stored[field] for field in original}, original)
        self.assertEqual(list(stored['tree'].values()), [original['procedure']])
        experience = stored['experience_text']
        self.assertIn('## Transferable lesson', experience)
        # CRLF in the procedure comes back as a plain newline in the lesson text.
        self.assertIn(
            '- **lesson**: Procedure:\nĐọc đầu vào.\nGiữ bằng chứng.\nXong.\n', experience
        )
        self.assertIn('untested', experience)
        self.assertIn('1 skills; 0 always-on chars', published['index_text'])
        self.assertIn(original['cue'], published['index_text'])
        # Neither the private brain name nor the on-disk root may leak into what is returned.
        serialized = json.dumps(published)
        self.assertNotIn('private-brain-name', serialized)
        self.assertNotIn(str(self.snapshot._root), serialized)
        self.assertTrue(
            all(
                path.startswith('procedures/recipe-') and path.endswith('/SKILL.md')
                for path in stored['tree']
            )
        )

    def test_retain_one_forget_all_and_no_entry(self):
        recipes = [recipe(n) for n in range(3)]
        self.snapshot.replace(recipes)
        self.assertEqual(len(self.snapshot.read()['entries']), 3)

        kept = self.snapshot.replace([recipes[1]])
        self.assertEqual([stored['recipe_id'] for stored in kept['entries']], ['recipe_1'])
        self.assertEqual(len(self.snapshot._library.entries()), 1)

        emptied = self.snapshot.replace([])
        self.assertEqual(emptied['entries'], [])
        self.assertEqual(self.snapshot._library.entries(), [])
        self.assertIsNone(self.snapshot._library.context_dir())
        self.assertIn('empty', emptied['index_text'])
        self.assertEqual(emptied, self.snapshot.read())

    def test_negative_and_confounded_verdicts_never_upgrade(self):
        for verdict in VERDICTS:
            stored = self.snapshot.replace([recipe(verdict=verdict)])['entries'][0]
            self.assertEqual(stored['verdict'], verdict)
            self.assertIn('verdict: ' + verdict, stored['experience_text'])

    def test_caller_and_result_mutation_may_not_change_snapshot(self):
        recipes = [recipe()]
        published = self.snapshot.replace(recipes)
        expected = copy.deepcopy(published)
        # Scribble over both the input list and the returned value.
        recipes[0]['procedure'] = 'Changed'
        recipes.clear()
        published['entries'][0]['tree'].clear()
        published['entries'][0]['cue'] = 'Changed'
        self.assertEqual(self.snapshot.read(), expected)

    def test_identity_is_fixed_deterministic_and_scope_separated(self):
        with snapshot_module.RecipeSnapshot(**snapshot_identity()) as twin:
            # Same identity: a separate root, yet byte-for-byte the same result.
            self.assertNotEqual(twin._root, self.snapshot._root)
            self.assertEqual(twin.replace([recipe()]), self.snapshot.replace([recipe()]))
        for override in (
            {'brain_id': 'other'},
            {'scope_hash': sha_text('other')},
            {'engine_config_hash': sha_text('other')},
            {'language': 'en'},
        ):
            with snapshot_module.RecipeSnapshot(**snapshot_identity(**override)) as other:
                self.assertNotEqual(
                    other.replace([recipe()])['snapshot_hash'],
                    self.snapshot.read()['snapshot_hash'],
                )

    def test_rejected_projection_leaves_previous_snapshot_intact(self):
        expected = self.snapshot.replace([recipe()])
        for invalid in invalid_replacements():
            with self.subTest(invalid=repr(invalid)[:100]):
                with self.assertRaises((TypeError, ValueError)):
                    self.snapshot.replace(invalid)
                self.assertEqual(self.snapshot.read(), expected)

    def test_engineering_byte_bounds_and_empty_strings_are_literal(self):
        # Exactly at each limit is still accepted (one past it is refused above).
        at_limits = dict(
            recipe(),
            cue='é' * 500,
            procedure='x' * 16384,
            evidence_summary='x' * 8192,
            confidence_basis='x' * 4096,
        )
        self.assertEqual(len(self.snapshot.replace([at_limits])['entries']), 1)
        empty = dict(recipe(), cue='', procedure='', evidence_summary='', confidence_basis='')
        self.assertEqual(self.snapshot.replace([empty])['entries'][0]['procedure'], '')

    def test_generated_prefix_collision_refuses_before_vendor_mutation(self):
        expected = self.snapshot.replace([recipe()])
        same_name = patch.object(snapshot_module, '_name', return_value='a' * 32)
        vendor_tripwire = patch.object(
            snapshot_module.Library, 'retain', side_effect=AssertionError('vendor reached')
        )
        with same_name, vendor_tripwire:
            with self.assertRaises(ValueError):
                self.snapshot.replace([recipe(2), recipe(3)])
        self.assertEqual(self.snapshot.read(), expected)

    def test_combined_serialized_bound_refuses_escaped_control_expansion(self):
        expected = self.snapshot.replace([recipe()])
        # Each newline is one byte raw but two once escaped, so together these overflow.
        newline_heavy = [dict(recipe(n), procedure='\n' * 16384) for n in range(3)]
        with self.assertRaises(ValueError):
            self.snapshot.replace(newline_heavy)
        self.assertEqual(self.snapshot.read(), expected)

    def test_invalid_identity_and_public_path_or_surface_are_rejected(self):
        base = snapshot_identity(brain_id='brain', language='en')
        for override in (
            {'brain_id': ''},
            {'brain_id': 'é' * 501},
            {'brain_id': '\0'},
            {'scope_hash': '0' * 63},
            {'engine_config_hash': 'A' * 64},
            {'language': 'fr'},
            {'root': 'C:/outside'},
            {'surface': object()},
        ):
            with self.subTest(changed=override), self.assertRaises((ValueError, TypeError)):
                snapshot_module.RecipeSnapshot(**dict(base, **override))

    def test_genuine_library_methods_are_used(self):
        called = []
        for verb in VENDOR_VERBS:
            real = getattr(snapshot_module.Library, verb)

            def recording(library, *args, _real=real, _verb=verb, **kwargs):
                called.append(_verb)
                return _real(library, *args, **kwargs)

            spy = patch.object(snapshot_module.Library, verb, recording)
            spy.start()
            self.addCleanup(spy.stop)
        self.snapshot.replace([recipe(1), recipe(2), recipe(3)])
        self.snapshot.replace([recipe(2)])
        self.snapshot.replace([])
        self.assertEqual(set(called), {'add', 'rebuild_index', 'tree_of', 'retain', 'forget'})

    def test_actual_library_flag_tripwire_and_no_experience_keep_inventory(self):
        from improvement_harness2_context import GRADER_VERDICT_MARKERS

        before = self.snapshot.read()
        name = snapshot_module._name(recipe())
        skill_path = f'procedures/recipe-{name}/SKILL.md'
        library = self.snapshot._library
        for marker in GRADER_VERDICT_MARKERS:
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                library.add(
                    name,
                    {skill_path: marker},
                    experience={'cue': 'cue', 'lesson': 'lesson', 'evidence': 'evidence'},
                )
        # With no experience to record, add quietly does nothing.
        self.assertIsNone(library.add(name, {skill_path: 'plain'}, experience='NO_ENTRY'))
        self.assertIsNone(library.add(name, {skill_path: 'plain'}, experience={}))
        self.assertEqual(self.snapshot.read(), before)
        self.assertEqual(library.entries(), [])

    def test_mutating_vendor_failure_poisons_and_clears_projection(self):
        self.snapshot.replace([recipe()])
        real_add = snapshot_module.Library.add

        def add_then_fail(library, *args, **kwargs):
            real_add(library, *args, **kwargs)
            raise OSError('injected after real vendor mutation')

        with patch.object(snapshot_module.Library, 'add', add_then_fail):
            with self.assertRaises(OSError):
                self.snapshot.replace([recipe(2)])
        self.assertEqual(self.snapshot._entries, [])
        self.assert_unusable()

    def test_unexpected_mutation_during_vendor_read_never_publishes(self):
        self.snapshot.replace([recipe()])
        index_file = self.snapshot._library.index
        saved_index = index_file.read_bytes()
        real_tree_of = snapshot_module.Library.tree_of

        def tree_of_then_tamper(library, *args, **kwargs):
            tree = real_tree_of(library, *args, **kwargs)
            index_file.write_text('unexpected index mutation', encoding='utf-8')
            return tree

        try:
            with patch.object(snapshot_module.Library, 'tree_of', tree_of_then_tamper):
                self.assert_refused(self.snapshot.read)
        finally:
            index_file.write_bytes(saved_index)
        self.assertEqual(self.snapshot._entries, [])

    def test_suppressed_upstream_forget_failure_never_publishes_mixed_inventory(self):
        self.snapshot.replace([recipe(1), recipe(2)])
        earlier_paths = self.snapshot._paths([recipe(1), recipe(2)])
        real_rmtree = snapshot_module.shutil.rmtree

        def rmtree_skipping_silent_deletes(path, *args, **kwargs):
            # The vendor deletes with ignore_errors=True; make that delete do nothing at all.
            if kwargs.get('ignore_errors'):
                return
            return real_rmtree(path, *args, **kwargs)

        try:
            with patch.object(snapshot_module.shutil, 'rmtree', rmtree_skipping_silent_deletes):
                with self.assertRaises(RuntimeError):
                    self.snapshot.replace([recipe(3)])
            self.assertEqual(self.snapshot._entries, [])
            self.assert_refused(self.snapshot.read)
            self.snapshot.close()
            self.assertFalse(self.snapshot._root.exists())
        finally:
            # If the test failed with the root still there, allow the leftovers so cleanup works.
            if self.snapshot._root.exists():
                self.snapshot._allowed |= earlier_paths

    def test_actual_tree_reader_refuses_non_utf8_bytes(self):
        import improvement_harness2_tree as harness_tree

        self.snapshot.replace([recipe()])
        skill_file = next(self.snapshot._root.rglob('SKILL.md'))
        saved = skill_file.read_bytes()
        skill_file.write_bytes(b'\xff')
        try:
            entry_dir = self.snapshot._library.entry_dir(snapshot_module._name(recipe()))
            with self.assertRaises(UnicodeDecodeError):
                harness_tree.read_tree(snapshot_module._SURFACE, entry_dir / 'harness')
        finally:
            skill_file.write_bytes(saved)

    def test_allowed_file_tampering_and_unexpected_child_poison(self):
        self.snapshot.replace([recipe()])
        skill_file = next(self.snapshot._root.rglob('SKILL.md'))
        skill_file.write_text('unexpected mutation', encoding='utf-8')
        vendor_tripwire = patch.object(
            snapshot_module.Library, 'add', side_effect=AssertionError('must reject before vendor')
        )
        with vendor_tripwire, self.assertRaises(RuntimeError):
            self.snapshot.replace([recipe(2)])
        self.assert_refused(self.snapshot.read)
        # Teardown refuses too, until the test puts the original bytes back.
        self.assert_refused(self.snapshot.close)
        skill_file.write_bytes(recipe()['procedure'].encode('utf-8'))

    def test_unexpected_file_refuses_read_and_teardown_without_deleting_it(self):
        stray = self.snapshot._root / 'unexpected.txt'
        stray.write_text('outside planned inventory', encoding='utf-8')
        self.assert_refused(self.snapshot.read)
        self.assert_refused(self.snapshot.close)
        self.assertTrue(stray.exists())
        stray.unlink()

    def test_private_permissions_precede_vendor_plaintext(self):
        real_private_directory = snapshot_module._private_directory
        locked_roots = []

        def lock_while_empty(path):
            self.assertFalse(any(path.iterdir()))
            locked_roots.append(path)
            return real_private_directory(path)

        identity = snapshot_identity(brain_id='permissions', language='en')
        with patch.object(snapshot_module, '_private_directory', lock_while_empty):
            with snapshot_module.RecipeSnapshot(**identity) as private_snapshot:
                private_snapshot.replace([recipe()])
                if os.name != 'nt':
                    self.assertEqual(private_snapshot._root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(locked_roots), 1)

        refused_roots = []

        def refuse_lock(path):
            self.assertFalse(any(path.iterdir()))
            refused_roots.append(path)
            raise OSError('permissions denied')

        with patch.object(snapshot_module, '_private_directory', refuse_lock):
            with self.assertRaises(OSError):
                snapshot_module.RecipeSnapshot(**identity)
        self.assertEqual(len(refused_roots), 1)
        self.assertFalse(refused_roots[0].exists())

    def test_replaced_root_identity_refuses_teardown_and_holds_sentinel(self):
        root = self.snapshot._root
        parked = root.with_name(root.name + '-saved')
        # Swap the real root for a look-alike folder holding a file that must survive.
        root.rename(parked)
        root.mkdir()
        sentinel = root / 'sentinel.txt'
        sentinel.write_text('keep', encoding='utf-8')
        try:
            self.assert_refused(self.snapshot.read)
            self.assert_refused(self.snapshot.close)
            self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep')
        finally:
            sentinel.unlink()
            root.rmdir()
            parked.rename(root)

    def test_teardown_failure_is_honest_and_retryable(self):
        self.snapshot.replace([recipe()])
        root = self.snapshot._root
        with patch.object(snapshot_module.shutil, 'rmtree', side_effect=OSError('cleanup denied')):
            self.assert_refused(self.snapshot.close, OSError)
        self.assertTrue(root.exists())
        self.assert_refused(self.snapshot.read)
        self.snapshot.close()
        self.assertFalse(root.exists())
        # A second close after success is harmless.
        self.snapshot.close()

    def test_incomplete_teardown_failure_holds_safe_remainder_retryable(self):
        self.snapshot.replace([recipe()])
        index_file = self.snapshot._library.index
        saved_index = index_file.read_bytes()

        def delete_index_then_fail(root):
            self.assertEqual(root, self.snapshot._root)
            index_file.unlink()
            raise OSError('injected partial cleanup')

        try:
            with patch.object(snapshot_module.shutil, 'rmtree', delete_index_then_fail):
                self.assert_refused(self.snapshot.close, OSError)
            self.assert_refused(self.snapshot.read)
            self.snapshot.close()
            self.assertFalse(self.snapshot._root.exists())
        finally:
            if self.snapshot._root.exists() and not index_file.exists():
                index_file.write_bytes(saved_index)

    def test_close_serializes_with_barred_checked_vendor_operation(self):
        add_entered, release_add, closed = threading.Event(), threading.Event(), threading.Event()
        published, errors = [], []
        real_add = snapshot_module.Library.add

        def held_add(library, *args, **kwargs):
            add_entered.set()
            if not release_add.wait(15):
                raise AssertionError('test release not received')
            return real_add(library, *args, **kwargs)

        def replace_in_thread():
            try:
                published.append(self.snapshot.replace([recipe()]))
            except BaseException as error:
                errors.append(error)

        def close_in_thread():
            try:
                self.snapshot.close()
                closed.set()
            except BaseException as error:
                errors.append(error)

        with patch.object(snapshot_module.Library, 'add', held_add):
            writer = threading.Thread(target=replace_in_thread)
            closer = threading.Thread(target=close_in_thread)
            writer.start()
            try:
                self.assertTrue(add_entered.wait(15))
                closer.start()
                # close must queue behind the running replace, not cut in.
                self.assertFalse(closed.wait(0.1))
            finally:
                release_add.set()
                writer.join(20)
                if closer.ident:
                    closer.join(20)
        self.assertFalse(writer.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(published), 1)
        self.assertTrue(closed.is_set())
        self.assertFalse(self.snapshot._root.exists())
        self.assert_unusable()

    def check_link_escape(self, junction):
        self.snapshot.replace([recipe()])
        with tempfile.TemporaryDirectory(prefix='outside-') as outside:
            sentinel = Path(outside) / 'sentinel.txt'
            sentinel.write_text('keep', encoding='utf-8')
            link = self.snapshot._root / 'escape'
            if junction:
                made = subprocess.run(
                    ['cmd', '/c', 'mklink', '/J', str(link), outside],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
            else:
                link.symlink_to(outside, target_is_directory=True)
            vendor_tripwire = patch.object(
                snapshot_module.Library, 'retain', side_effect=AssertionError('vendor reached')
            )
            try:
                with vendor_tripwire, self.assertRaises(RuntimeError):
                    self.snapshot.replace([])
                self.assert_refused(self.snapshot.close)
                # Following the link would have deleted this.
                self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep')
            finally:
                if junction:
                    link.rmdir()
                else:
                    link.unlink()

    @unittest.skipUnless(os.name == 'nt', 'Windows junction coverage unavailable on POSIX')
    def test_actual_windows_junction_escape_is_rejected(self):
        self.check_link_escape(True)

    @unittest.skipIf(os.name == 'nt', 'POSIX symlink coverage unavailable on Windows')
    def test_actual_posix_symlink_escape_is_rejected(self):
        self.check_link_escape(False)

    def test_extracted_definitions_match_raw_and_ast_provenance(self):
        provenance_file = ROOT / 'third_party/harness2/LIBRARY-PROVENANCE.json'
        provenance = json.loads(provenance_file.read_text(encoding='utf-8'))
        for module_record in provenance['modules']:
            source = (ROOT / module_record['target']).read_bytes()
            self.assertEqual(hashlib.sha256(source).hexdigest(), module_record['target_sha256'])
            definitions = top_level_definitions(ast.parse(source.decode('utf-8')))
            lines = source.splitlines(keepends=True)
            for record in module_record['definitions']:
                node = definitions[record['name']]
                raw = definition_source(lines, node)
                self.assertEqual(hashlib.sha256(raw).hexdigest(), record['adapted_raw_sha256'])
                ast_hash = sha_text(ast.dump(node, include_attributes=False))
                self.assertEqual(ast_hash, record['adapted_ast_sha256'])
                # A definition with no recorded boundary change must equal its upstream source.
                if not record['boundary_diffs']:
                    self.assertEqual(record['source_raw_sha256'], record['adapted_raw_sha256'])
                    self.assertEqual(record['source_ast_sha256'], ast_hash)
        boundary_diffs = [
            diff
            for module_record in provenance['modules']
            for record in module_record['definitions']
            for diff in record['boundary_diffs']
        ]
        self.assertEqual(len(boundary_diffs), 3)


if __name__ == '__main__':
    unittest.main()
