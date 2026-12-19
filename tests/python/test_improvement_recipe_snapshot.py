"""Checks for RecipeSnapshot, the private on-disk projection of improvement recipes.

Every case opens a fresh snapshot under a throwaway owner root and looks at three things: what it
writes, what it hands back and what it refuses, including when the vendored Library underneath
is made to misbehave on purpose.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ast
import copy
import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

# Every state folder NAOTA could reach must live in a scratch tree before the module is imported.
SANDBOX = Path(tempfile.mkdtemp(prefix='recipe-tests-'))
for env_name, child in (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
):
    os.environ[env_name] = str(SANDBOX / child)

snapshot_module = (
    importlib.import_module('improvement_recipe_snapshot')
    if importlib.util.find_spec('improvement_recipe_snapshot')
    else None
)

VENDOR_VERBS = ('add', 'rebuild_index', 'tree_of', 'retain', 'forget')
VERDICTS = ('helped', 'hurt', 'no_observed_effect', 'confounded', 'untested')
PUBLISHED_KEYS = (
    'snapshot_hash',
    'entries',
    'index_text',
    'coverage',
    'authority_status',
    'business_proof',
)

# One bad field per recipe; replace() must refuse each of them on its own.
FIELD_FAULTS = (
    ('manifest_hash', 'A' * 64),
    ('verdict', 'proved'),
    ('surface', {}),
    ('root', 'C:/outside'),
    ('cue', '\0'),
    ('cue', 'é' * 501),
    ('procedure', 'a' * 16385),
    ('evidence_summary', 'a' * 8193),
    ('confidence_basis', 'a' * 4097),
    ('procedure', 'Bearer abcdefghijklmnop'),
    ('cue', 'deterministic_eval_summary'),
    ('evidence_summary', '"passed_count"'),
)
UNSAFE_RECIPE_IDS = ('../out', 'C:\\escape', '\\\\host\\share', 'x:ads', '\\\\?\\C:\\x', '/tmp/x')
BAD_IDENTITY_CHANGES = (
    {'brain_id': ''},
    {'brain_id': 'é' * 501},
    {'brain_id': '\0'},
    {'scope_hash': '0' * 63},
    {'engine_config_hash': 'A' * 64},
    {'language': 'fr'},
    {'root': 'C:/outside'},
    {'surface': object()},
)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def identity_kwargs(**changes):
    base = dict(
        brain_id='private-brain-name',
        scope_hash=digest('scope'),
        engine_config_hash=digest('engine'),
        language='vi',
    )
    base.update(changes)
    return base


def make_recipe(index=1, verdict='untested'):
    return {
        'recipe_id': f'recipe_{index}',
        'manifest_hash': digest(str(index)),
        'cue': 'Khi cần kiểm tra',
        'procedure': 'Đọc đầu vào.\nGiữ bằng chứng.\r\nXong.\n',
        'evidence_summary': 'Only the supplied observation.',
        'verdict': verdict,
        'confidence_basis': 'Fixture observation; no causal upgrade.',
    }


def refused_inputs():
    """Yield every argument replace() has to turn down, one fault per value."""
    yield from ('NO_ENTRY', 'Use a method', {})
    shared = make_recipe()
    yield [shared, shared]
    yield [make_recipe(index) for index in range(4)]
    for field, value in FIELD_FAULTS:
        yield [{**make_recipe(), field: value}]
    for recipe_id in UNSAFE_RECIPE_IDS:
        yield [{**make_recipe(), 'recipe_id': recipe_id}]


def module_bindings(tree):
    """Map each top-level name to the node that binds it.

    A plain assignment beats a def or class of the same name, and an annotated assignment beats
    both, so the nodes are applied lowest rank first (stable within a rank).
    """

    def ranked(node):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            return 0, node.name
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            return 1, node.targets[0].id
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            return 2, node.target.id
        return None

    tagged = [(ranked(node), node) for node in tree.body]
    bindings = {}
    for (_rank, name), node in sorted((pair for pair in tagged if pair[0]), key=lambda p: p[0][0]):
        bindings[name] = node
    return bindings


def raw_definition(lines, node):
    """Bytes of one definition from its first decorator through its last line."""
    start = min(item.lineno for item in [node, *getattr(node, 'decorator_list', [])])
    return b''.join(lines[start - 1 : node.end_lineno])


class RecipeSnapshotBehaviour(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            snapshot_module, msg='The actual Library private snapshot is not implemented'
        )
        self.store = snapshot_module.RecipeSnapshot(**identity_kwargs())
        self.addCleanup(self.store.close)

    # helpers

    def publish(self, *indexes):
        return self.store.replace([make_recipe(index) for index in indexes])

    def vendor(self):
        return self.store._library

    def vendor_trap(self, verb, message):
        """Patch a Library verb so that reaching it fails the test loudly."""
        return patch.object(snapshot_module.Library, verb, side_effect=AssertionError(message))

    def refuses(self, call, error=RuntimeError):
        with self.assertRaises(error):
            call()

    def assert_dead(self):
        self.refuses(self.store.read)
        self.refuses(lambda: self.store.replace([]))

    # publishing and reading back

    def test_first_publication_round_trips_tree_index_and_unicode(self):
        source = make_recipe()
        result = self.store.replace([source])
        self.assertEqual(result, self.store.read())
        self.assertEqual(set(result), set(PUBLISHED_KEYS))
        self.assertEqual(result['coverage'], 'derived_snapshot')
        self.assertEqual(result['authority_status'], 'not_checked')
        self.assertIs(result['business_proof'], False)

        entry = result['entries'][0]
        self.assertEqual({key: entry[key] for key in source}, source)
        self.assertEqual(list(entry['tree'].values()), [source['procedure']])
        lesson_text = entry['experience_text']
        # The CRLF inside the procedure is normalised to a bare newline in the lesson.
        for fragment in (
            '## Transferable lesson',
            '- **lesson**: Procedure:\nĐọc đầu vào.\nGiữ bằng chứng.\nXong.\n',
            'untested',
        ):
            self.assertIn(fragment, lesson_text)
        for fragment in ('1 skills; 0 always-on chars', source['cue']):
            self.assertIn(fragment, result['index_text'])
        # What comes back may name neither the private brain nor the folder on disk.
        as_json = json.dumps(result)
        for secret in ('private-brain-name', str(self.store._root)):
            self.assertNotIn(secret, as_json)
        self.assertTrue(
            all(
                tree_path.startswith('procedures/recipe-') and tree_path.endswith('/SKILL.md')
                for tree_path in entry['tree']
            )
        )

    def test_narrowing_then_emptying_the_inventory(self):
        trio = [make_recipe(index) for index in range(3)]
        self.store.replace(trio)
        self.assertEqual(len(self.store.read()['entries']), 3)

        narrowed = self.store.replace(trio[1:2])
        self.assertEqual([entry['recipe_id'] for entry in narrowed['entries']], ['recipe_1'])
        self.assertEqual(len(self.vendor().entries()), 1)

        cleared = self.store.replace([])
        self.assertEqual(cleared['entries'], [])
        self.assertEqual(self.vendor().entries(), [])
        self.assertIsNone(self.vendor().context_dir())
        self.assertIn('empty', cleared['index_text'])
        self.assertEqual(cleared, self.store.read())

    def test_every_verdict_is_stored_exactly_as_given(self):
        for verdict in VERDICTS:
            entry = self.store.replace([make_recipe(verdict=verdict)])['entries'][0]
            self.assertEqual(entry['verdict'], verdict)
            self.assertIn(f'verdict: {verdict}', entry['experience_text'])

    def test_scribbling_on_input_or_output_leaves_snapshot_alone(self):
        inputs = [make_recipe()]
        first = self.store.replace(inputs)
        frozen = copy.deepcopy(first)
        inputs[0]['procedure'] = 'Changed'
        inputs.clear()
        handed_back = first['entries'][0]
        handed_back['tree'].clear()
        handed_back['cue'] = 'Changed'
        self.assertEqual(self.store.read(), frozen)

    def test_identity_drives_the_hash_and_twins_agree(self):
        with snapshot_module.RecipeSnapshot(**identity_kwargs()) as twin:
            # Same identity, separate folder, identical outcome.
            self.assertNotEqual(twin._root, self.store._root)
            self.assertEqual(twin.replace([make_recipe()]), self.store.replace([make_recipe()]))
        other = digest('other')
        for change in (
            {'brain_id': 'other'},
            {'scope_hash': other},
            {'engine_config_hash': other},
            {'language': 'en'},
        ):
            with snapshot_module.RecipeSnapshot(**identity_kwargs(**change)) as neighbour:
                their_hash = neighbour.replace([make_recipe()])['snapshot_hash']
                self.assertNotEqual(their_hash, self.store.read()['snapshot_hash'])

    # refusals that must not disturb the published state

    def test_refused_replacement_keeps_the_last_good_snapshot(self):
        baseline = self.publish(1)
        for bad in refused_inputs():
            with self.subTest(invalid=repr(bad)[:100]):
                self.assertRaises((TypeError, ValueError), self.store.replace, bad)
                self.assertEqual(self.store.read(), baseline)

    def test_values_exactly_at_each_limit_and_blank_values_are_kept(self):
        # One byte over each of these limits is in FIELD_FAULTS above.
        limits = {
            'cue': 'é' * 500,
            'procedure': 'x' * 16384,
            'evidence_summary': 'x' * 8192,
            'confidence_basis': 'x' * 4096,
        }
        self.assertEqual(len(self.store.replace([{**make_recipe(), **limits}])['entries']), 1)
        blanks = dict.fromkeys(limits, '')
        kept = self.store.replace([{**make_recipe(), **blanks}])['entries'][0]
        self.assertEqual(kept['procedure'], '')

    def test_colliding_generated_names_stop_before_the_vendor_runs(self):
        baseline = self.publish(1)
        one_name = patch.object(snapshot_module, '_name', return_value='a' * 32)
        with one_name, self.vendor_trap('retain', 'vendor reached'):
            self.assertRaises(ValueError, self.publish, 2, 3)
        self.assertEqual(self.store.read(), baseline)

    def test_escaped_newlines_count_against_the_combined_limit(self):
        baseline = self.publish(1)
        # A newline costs one byte raw and two once escaped, so three of these overflow together.
        bloated = [{**make_recipe(index), 'procedure': '\n' * 16384} for index in range(3)]
        self.assertRaises(ValueError, self.store.replace, bloated)
        self.assertEqual(self.store.read(), baseline)

    def test_bad_identity_root_or_surface_cannot_open_a_snapshot(self):
        base = identity_kwargs(brain_id='brain', language='en')
        for change in BAD_IDENTITY_CHANGES:
            with self.subTest(changed=change), self.assertRaises((ValueError, TypeError)):
                snapshot_module.RecipeSnapshot(**{**base, **change})

    # the vendored Library underneath

    def test_the_real_library_verbs_are_all_exercised(self):
        seen = set()

        def recorder_for(verb):
            genuine = getattr(snapshot_module.Library, verb)

            def recorder(library, *args, **kwargs):
                seen.add(verb)
                return genuine(library, *args, **kwargs)

            return recorder

        for verb in VENDOR_VERBS:
            spy = patch.object(snapshot_module.Library, verb, recorder_for(verb))
            spy.start()
            self.addCleanup(spy.stop)
        self.publish(1, 2, 3)
        self.publish(2)
        self.publish()
        self.assertEqual(seen, set(VENDOR_VERBS))

    def test_library_rejects_grader_markers_and_ignores_empty_experience(self):
        from improvement_harness2_context import GRADER_VERDICT_MARKERS

        snapshot_before = self.store.read()
        entry_name = snapshot_module._name(make_recipe())
        skill = f'procedures/recipe-{entry_name}/SKILL.md'
        library = self.vendor()
        for marker in GRADER_VERDICT_MARKERS:
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                library.add(
                    entry_name,
                    {skill: marker},
                    experience={'cue': 'cue', 'lesson': 'lesson', 'evidence': 'evidence'},
                )
        # Nothing to record means add() returns without touching anything.
        for nothing in ('NO_ENTRY', {}):
            self.assertIsNone(library.add(entry_name, {skill: 'plain'}, experience=nothing))
        self.assertEqual(self.store.read(), snapshot_before)
        self.assertEqual(library.entries(), [])

    def test_vendor_failing_after_it_wrote_kills_the_snapshot(self):
        self.publish(1)
        genuine_add = snapshot_module.Library.add

        def add_and_break(library, *args, **kwargs):
            genuine_add(library, *args, **kwargs)
            raise OSError('the vendor wrote, then the test broke it')

        with patch.object(snapshot_module.Library, 'add', add_and_break):
            self.assertRaises(OSError, self.publish, 2)
        self.assertEqual(self.store._entries, [])
        self.assert_dead()

    def test_index_changing_under_a_read_is_never_published(self):
        self.publish(1)
        index_path = self.vendor().index
        self.addCleanup(index_path.write_bytes, index_path.read_bytes())
        genuine_tree_of = snapshot_module.Library.tree_of

        def tree_of_and_scribble(library, *args, **kwargs):
            tree = genuine_tree_of(library, *args, **kwargs)
            index_path.write_text('unexpected index mutation', encoding='utf-8')
            return tree

        with patch.object(snapshot_module.Library, 'tree_of', tree_of_and_scribble):
            self.refuses(self.store.read)
        self.assertEqual(self.store._entries, [])

    def test_a_silently_skipped_forget_never_yields_a_mixed_inventory(self):
        pair = [make_recipe(1), make_recipe(2)]
        self.store.replace(pair)
        planned = self.store._paths(pair)
        genuine_rmtree = snapshot_module.shutil.rmtree

        def rmtree_ignoring_quiet_calls(path, *args, **kwargs):
            # Library.forget passes ignore_errors=True; exactly those calls now do nothing.
            if not kwargs.get('ignore_errors'):
                return genuine_rmtree(path, *args, **kwargs)
            return None

        quiet_rmtree = patch.object(snapshot_module.shutil, 'rmtree', rmtree_ignoring_quiet_calls)
        try:
            with quiet_rmtree, self.assertRaises(RuntimeError):
                self.publish(3)
            self.assertEqual(self.store._entries, [])
            self.refuses(self.store.read)
            self.store.close()
            self.assertFalse(self.store._root.exists())
        finally:
            # On a failure the leftovers are whitelisted so the cleanup close can still run.
            if self.store._root.exists():
                self.store._allowed |= planned

    # tampering with files on disk

    def test_tree_reader_rejects_bytes_that_are_not_utf8(self):
        import improvement_harness2_tree as harness_tree

        self.publish(1)
        skill_md = next(self.store._root.rglob('SKILL.md'))
        self.addCleanup(skill_md.write_bytes, skill_md.read_bytes())
        skill_md.write_bytes(b'\xff')
        folder = self.vendor().entry_dir(snapshot_module._name(make_recipe()))
        self.assertRaises(
            UnicodeDecodeError, harness_tree.read_tree, snapshot_module._SURFACE, folder / 'harness'
        )

    def test_edited_skill_file_poisons_before_the_vendor_is_called(self):
        self.publish(1)
        skill_md = next(self.store._root.rglob('SKILL.md'))
        skill_md.write_text('unexpected mutation', encoding='utf-8')
        with self.vendor_trap('add', 'must reject before vendor'), self.assertRaises(RuntimeError):
            self.publish(2)
        self.refuses(self.store.read)
        # Closing is refused as well until the original bytes are restored.
        self.refuses(self.store.close)
        skill_md.write_bytes(make_recipe()['procedure'].encode('utf-8'))

    def test_stray_file_blocks_read_and_close_and_is_left_in_place(self):
        stray = self.store._root / 'unexpected.txt'
        stray.write_text('outside planned inventory', encoding='utf-8')
        self.refuses(self.store.read)
        self.refuses(self.store.close)
        self.assertTrue(stray.exists())
        stray.unlink()

    def test_root_is_locked_down_before_the_vendor_writes_anything(self):
        genuine_private = snapshot_module._private_directory
        granted, denied = [], []

        def lock_empty_root(folder):
            self.assertFalse(any(folder.iterdir()))
            granted.append(folder)
            return genuine_private(folder)

        def deny_empty_root(folder):
            self.assertFalse(any(folder.iterdir()))
            denied.append(folder)
            raise OSError('permissions denied')

        identity = identity_kwargs(brain_id='permissions', language='en')
        with patch.object(snapshot_module, '_private_directory', lock_empty_root):
            with snapshot_module.RecipeSnapshot(**identity) as locked:
                locked.replace([make_recipe()])
                if os.name != 'nt':
                    self.assertEqual(locked._root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(granted), 1)

        with patch.object(snapshot_module, '_private_directory', deny_empty_root):
            self.assertRaises(OSError, snapshot_module.RecipeSnapshot, **identity)
        self.assertEqual(len(denied), 1)
        self.assertFalse(denied[0].exists())

    def test_swapped_root_folder_is_refused_and_its_file_survives(self):
        real_root = self.store._root
        parked = real_root.with_name(f'{real_root.name}-saved')
        # Move the real folder aside and put a look-alike with a must-keep file in its place.
        real_root.rename(parked)
        real_root.mkdir()
        keeper = real_root / 'sentinel.txt'
        keeper.write_text('keep', encoding='utf-8')

        def put_back():
            keeper.unlink()
            real_root.rmdir()
            parked.rename(real_root)

        self.addCleanup(put_back)
        self.refuses(self.store.read)
        self.refuses(self.store.close)
        self.assertEqual(keeper.read_text(encoding='utf-8'), 'keep')

    # closing

    def test_failed_close_reports_the_error_and_can_be_retried(self):
        self.publish(1)
        root = self.store._root
        with patch.object(snapshot_module.shutil, 'rmtree', side_effect=OSError('cleanup denied')):
            self.refuses(self.store.close, OSError)
        self.assertTrue(root.exists())
        self.refuses(self.store.read)
        self.store.close()
        self.assertFalse(root.exists())
        # Closing again after a clean close does nothing.
        self.store.close()

    def test_half_finished_close_keeps_the_rest_and_can_be_retried(self):
        self.publish(1)
        index_path = self.vendor().index
        saved = index_path.read_bytes()

        def drop_index_then_fail(folder):
            self.assertEqual(folder, self.store._root)
            index_path.unlink()
            raise OSError('injected partial cleanup')

        try:
            with patch.object(snapshot_module.shutil, 'rmtree', drop_index_then_fail):
                self.refuses(self.store.close, OSError)
            self.refuses(self.store.read)
            self.store.close()
            self.assertFalse(self.store._root.exists())
        finally:
            if self.store._root.exists() and not index_path.exists():
                index_path.write_bytes(saved)

    def test_close_waits_for_a_replace_already_inside_the_vendor(self):
        entered, release, closed = (threading.Event() for _ in range(3))
        results, failures = [], []
        genuine_add = snapshot_module.Library.add

        def blocking_add(library, *args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise AssertionError('the test never released add')
            return genuine_add(library, *args, **kwargs)

        def thread_running(work):
            def body():
                try:
                    work()
                except BaseException as error:
                    failures.append(error)

            return threading.Thread(target=body)

        def close_and_flag():
            self.store.close()
            closed.set()

        writer = thread_running(lambda: results.append(self.publish(1)))
        closer = thread_running(close_and_flag)
        with patch.object(snapshot_module.Library, 'add', blocking_add):
            writer.start()
            try:
                self.assertTrue(entered.wait(15))
                closer.start()
                # The close has to queue behind the replace instead of cutting in.
                self.assertFalse(closed.wait(0.1))
            finally:
                release.set()
                writer.join(20)
                if closer.ident:
                    closer.join(20)
        for worker in (writer, closer):
            self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        self.assertTrue(closed.is_set())
        self.assertFalse(self.store._root.exists())
        self.assert_dead()

    # links pointing out of the root

    def assert_link_is_not_followed(self, junction):
        self.publish(1)
        with tempfile.TemporaryDirectory(prefix='outside-') as outside_dir:
            keeper = Path(outside_dir) / 'sentinel.txt'
            keeper.write_text('keep', encoding='utf-8')
            escape = self.store._root / 'escape'
            if junction:
                made = subprocess.run(
                    ['cmd', '/c', 'mklink', '/J', str(escape), outside_dir],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
                remove_link = escape.rmdir
            else:
                escape.symlink_to(outside_dir, target_is_directory=True)
                remove_link = escape.unlink
            try:
                with self.vendor_trap('retain', 'vendor reached'), self.assertRaises(RuntimeError):
                    self.store.replace([])
                self.refuses(self.store.close)
                # Had the link been followed, this file would be gone.
                self.assertEqual(keeper.read_text(encoding='utf-8'), 'keep')
            finally:
                remove_link()

    @unittest.skipUnless(os.name == 'nt', 'junctions only exist on Windows')
    def test_windows_junction_out_of_the_root_is_refused(self):
        self.assert_link_is_not_followed(junction=True)

    @unittest.skipIf(os.name == 'nt', 'symlink case is covered on POSIX only')
    def test_posix_symlink_out_of_the_root_is_refused(self):
        self.assert_link_is_not_followed(junction=False)

    # provenance of the extracted Library code

    def test_extracted_code_matches_its_recorded_hashes(self):
        manifest_path = ROOT / 'third_party/harness2/LIBRARY-PROVENANCE.json'
        modules = json.loads(manifest_path.read_text(encoding='utf-8'))['modules']
        for module_entry in modules:
            code = (ROOT / module_entry['target']).read_bytes()
            self.assertEqual(hashlib.sha256(code).hexdigest(), module_entry['target_sha256'])
            bindings = module_bindings(ast.parse(code.decode('utf-8')))
            code_lines = code.splitlines(keepends=True)
            for item in module_entry['definitions']:
                node = bindings[item['name']]
                raw_hash = hashlib.sha256(raw_definition(code_lines, node)).hexdigest()
                self.assertEqual(raw_hash, item['adapted_raw_sha256'])
                tree_hash = digest(ast.dump(node, include_attributes=False))
                self.assertEqual(tree_hash, item['adapted_ast_sha256'])
                # Untouched definitions must still be byte- and tree-equal to upstream.
                if not item['boundary_diffs']:
                    self.assertEqual(item['source_raw_sha256'], item['adapted_raw_sha256'])
                    self.assertEqual(item['source_ast_sha256'], tree_hash)
        diff_total = sum(
            len(item['boundary_diffs']) for entry in modules for item in entry['definitions']
        )
        self.assertEqual(diff_total, 3)


if __name__ == '__main__':
    unittest.main()
